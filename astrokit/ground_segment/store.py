"""SQLite store for the company stream.

Schema follows the official 16-Tick WebSocket Ingestor cookbook
(stream_cursor, stream_packets keyed by (stream_epoch, seq), geoscan_cells,
flight_logs) with these additions:

  * geoscan_cells also keeps co2_atm_available and the source packet
    (the protocol ICD 5.4 lists co2_atm_available; the cookbook omits it);
  * assay_discoveries (ICD 5.5), epoch_transitions + stream_gaps (ICD 4.1:
    "Record the epoch transition", "Log the gap"), state_snapshots
    (optional cold-recovery resyncs);
  * action_dispatches / mission_state for the daemon;
  * views: telemetry (one row per telemetry_pulse), assembly_telemetry
    (one row per assembly per pulse), action_receipts.

stream_packets.payload_json stores the envelope's `data` object (as the
cookbook does). Thread-safety: one Store per thread; WAL lets the ingestor
write while the daemon reads.
"""
import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS stream_cursor (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    stream_epoch  INTEGER NOT NULL DEFAULT 0,
    last_seq      INTEGER NOT NULL DEFAULT 0,
    updated_at    TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS stream_packets (
    stream_epoch  INTEGER NOT NULL,
    seq           INTEGER NOT NULL,
    tick          INTEGER NOT NULL,
    kind          TEXT    NOT NULL,
    payload_json  TEXT    NOT NULL,
    received_at   TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (stream_epoch, seq)
);
CREATE INDEX IF NOT EXISTS idx_packets_kind_tick
    ON stream_packets (kind, tick DESC);
CREATE TABLE IF NOT EXISTS geoscan_cells (
    body_id            TEXT    NOT NULL,
    lat_deg            REAL    NOT NULL,
    lon_deg            REAL    NOT NULL,
    scanned_tick       INTEGER NOT NULL,
    noise_sigma        REAL    NOT NULL,
    grades_json        TEXT    NOT NULL,
    terrain_slope_deg  REAL    NOT NULL,
    boulder_hazard     REAL    NOT NULL,
    horizon_sun_mask   REAL    NOT NULL,
    co2_atm_available  INTEGER,
    stream_epoch       INTEGER,
    seq                INTEGER,
    PRIMARY KEY (body_id, lat_deg, lon_deg, scanned_tick)
);
CREATE TABLE IF NOT EXISTS flight_logs (
    flight_id             TEXT    PRIMARY KEY,
    tick                  INTEGER NOT NULL,
    assembly_id           TEXT    NOT NULL,
    phase                 TEXT    NOT NULL,
    outcome               TEXT    NOT NULL,
    diagnostic            TEXT    NOT NULL,
    achieved_apoapsis_m   REAL,
    achieved_periapsis_m  REAL,
    payload_json          TEXT    NOT NULL
);
CREATE TABLE IF NOT EXISTS assay_discoveries (
    stream_epoch       INTEGER NOT NULL,
    seq                INTEGER NOT NULL,
    tick               INTEGER NOT NULL,
    node_id            TEXT    NOT NULL,
    survey_level       INTEGER,
    direct_survey      INTEGER,
    revealed_json      TEXT,
    discovered_quirk   TEXT,
    PRIMARY KEY (stream_epoch, seq)
);
CREATE TABLE IF NOT EXISTS epoch_transitions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    old_epoch      INTEGER,
    old_last_seq   INTEGER,
    new_epoch      INTEGER NOT NULL,
    hello_json     TEXT,
    at             TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS stream_gaps (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    stream_epoch   INTEGER NOT NULL,
    from_seq       INTEGER NOT NULL,
    to_seq         INTEGER,
    reason         TEXT NOT NULL,
    detail_json    TEXT,
    at             TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS state_snapshots (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    stream_epoch   INTEGER,
    endpoint       TEXT NOT NULL,
    tick           INTEGER,
    payload_json   TEXT NOT NULL,
    at             TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS action_dispatches (
    idempotency_key   TEXT PRIMARY KEY,
    mission_id        TEXT NOT NULL,
    step_name         TEXT NOT NULL,
    target_tick       INTEGER NOT NULL,
    actions_json      TEXT NOT NULL,
    status            TEXT NOT NULL,      -- planned|queued|confirmed|failed|error
    http_status       INTEGER,
    response_json     TEXT,
    dispatch_tick     INTEGER,
    attempts          INTEGER NOT NULL DEFAULT 0,
    receipt_epoch     INTEGER,
    receipt_seq       INTEGER,
    receipt_ok        INTEGER,
    receipt_summary   TEXT,
    created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_dispatch_receipt
    ON action_dispatches (receipt_epoch, receipt_seq)
    WHERE receipt_seq IS NOT NULL;
CREATE TABLE IF NOT EXISTS mission_state (
    mission_id   TEXT NOT NULL,
    key          TEXT NOT NULL,
    value_json   TEXT NOT NULL,
    updated_at   TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (mission_id, key)
);
CREATE VIEW IF NOT EXISTS telemetry AS
SELECT stream_epoch, seq, tick,
       json_extract(payload_json, '$.cash')                        AS cash,
       json_extract(payload_json, '$.credit_debt')                 AS credit_debt,
       json_extract(payload_json, '$.beamed_power_revenue_usd')    AS beamed_power_revenue_usd,
       json_extract(payload_json, '$.orbital_compute_revenue_usd') AS orbital_compute_revenue_usd,
       json_extract(payload_json, '$.home_spaceport_id')           AS home_spaceport_id,
       json_extract(payload_json, '$.home_weather.clearance')      AS weather_clearance,
       json_extract(payload_json, '$.home_weather.wind_shear_ms')  AS wind_shear_ms,
       json_extract(payload_json, '$.home_weather.next_clear_eta_ticks') AS next_clear_eta_ticks,
       json_extract(payload_json, '$.in_transit_count')            AS in_transit_count,
       json_extract(payload_json, '$.command_queue_len')           AS command_queue_len,
       payload_json
FROM stream_packets WHERE kind = 'telemetry_pulse';
CREATE VIEW IF NOT EXISTS assembly_telemetry AS
SELECT p.stream_epoch, p.seq, p.tick,
       json_extract(a.value, '$.assembly_id') AS assembly_id,
       json_extract(a.value, '$.label')       AS label,
       json_extract(a.value, '$.node_id')     AS node_id,
       json_extract(a.value, '$.in_transit')  AS in_transit,
       json_extract(a.value, '$.link_tier')   AS link_tier,
       json_extract(a.value, '$.health')      AS health,
       json_extract(a.value, '$.fuel_t')      AS fuel_t,
       json_extract(a.value, '$.battery_kwh') AS battery_kwh,
       a.value                                AS assembly_json
FROM stream_packets p, json_each(p.payload_json, '$.assemblies') a
WHERE p.kind = 'telemetry_pulse';
CREATE VIEW IF NOT EXISTS action_receipts AS
SELECT stream_epoch, seq, tick,
       json_extract(payload_json, '$.ok')         AS ok,
       json_extract(payload_json, '$.summary')    AS summary,
       json_extract(payload_json, '$.created_id') AS created_id,
       json_extract(payload_json, '$.command_id') AS command_id,
       payload_json
FROM stream_packets WHERE kind = 'action_receipt';
"""


class Store:
    def __init__(self, path, timeout=30.0):
        self.path = path
        self.conn = sqlite3.connect(path, timeout=timeout)
        self.conn.row_factory = sqlite3.Row
        if path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA synchronous=NORMAL;")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self):
        self.conn.close()

    # ------------------------------------------------------------ cursor
    def cursor(self):
        """(stream_epoch, last_seq); (None, 0) on a fresh DB."""
        row = self.conn.execute(
            "SELECT stream_epoch, last_seq FROM stream_cursor WHERE id = 1"
        ).fetchone()
        return (row[0], row[1]) if row else (None, 0)

    def set_cursor(self, epoch, last_seq):
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO stream_cursor "
                "(id, stream_epoch, last_seq, updated_at) "
                "VALUES (1, ?, ?, CURRENT_TIMESTAMP)", (epoch, last_seq))

    # ----------------------------------------------------------- packets
    def persist_packet(self, epoch, pkt):
        """Store one envelope {seq, tick, kind, data} idempotently and
        advance the cursor to max(last_seq, seq) in the same transaction.
        Returns True if the packet was new."""
        seq, tick, kind = int(pkt["seq"]), int(pkt["tick"]), pkt["kind"]
        data = pkt.get("data") or {}
        c = self.conn
        with c:
            cur = c.execute(
                "INSERT OR IGNORE INTO stream_packets "
                "(stream_epoch, seq, tick, kind, payload_json) "
                "VALUES (?, ?, ?, ?, ?)",
                (epoch, seq, tick, kind, json.dumps(data, sort_keys=True)))
            new = cur.rowcount == 1
            if new:
                self._fan_out(epoch, seq, tick, kind, data)
            c.execute(
                "INSERT INTO stream_cursor (id, stream_epoch, last_seq) "
                "VALUES (1, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                "last_seq = CASE WHEN stream_epoch = excluded.stream_epoch "
                "THEN MAX(last_seq, excluded.last_seq) "
                "ELSE excluded.last_seq END, "
                "stream_epoch = excluded.stream_epoch, "
                "updated_at = CURRENT_TIMESTAMP", (epoch, seq))
        return new

    def _fan_out(self, epoch, seq, tick, kind, data):
        c = self.conn
        if kind == "recon_geoscan":
            for cell in data.get("cells", []) or []:
                co2 = cell.get("co2_atm_available")
                c.execute(
                    "INSERT OR REPLACE INTO geoscan_cells (body_id, lat_deg, "
                    "lon_deg, scanned_tick, noise_sigma, grades_json, "
                    "terrain_slope_deg, boulder_hazard, horizon_sun_mask, "
                    "co2_atm_available, stream_epoch, seq) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (cell.get("body_id", data.get("body_id")),
                     cell["lat_deg"], cell["lon_deg"],
                     cell.get("scanned_tick", tick),
                     cell.get("noise_sigma", 0.0),
                     json.dumps(cell.get("grades", {}), sort_keys=True),
                     cell.get("terrain_slope_deg", 0.0),
                     cell.get("boulder_hazard", 0.0),
                     cell.get("horizon_sun_mask", 0.0),
                     None if co2 is None else int(bool(co2)), epoch, seq))
        elif kind == "flight_playback":
            c.execute(
                "INSERT OR REPLACE INTO flight_logs (flight_id, tick, "
                "assembly_id, phase, outcome, diagnostic, "
                "achieved_apoapsis_m, achieved_periapsis_m, payload_json) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (data.get("id") or "e%d-s%d" % (epoch, seq),
                 data.get("tick", tick), data.get("assembly_id", ""),
                 data.get("phase", ""), data.get("outcome", ""),
                 data.get("diagnostic", ""), data.get("achieved_apoapsis_m"),
                 data.get("achieved_periapsis_m"),
                 json.dumps(data, sort_keys=True)))
        elif kind == "assay_discovery":
            ds = data.get("direct_survey")
            c.execute(
                "INSERT OR IGNORE INTO assay_discoveries VALUES "
                "(?,?,?,?,?,?,?,?)",
                (epoch, seq, tick, data.get("node_id", ""),
                 data.get("survey_level"),
                 None if ds is None else int(bool(ds)),
                 json.dumps(data.get("revealed_deposits"), sort_keys=True),
                 data.get("discovered_quirk")))

    # ------------------------------------------------------- bookkeeping
    def record_epoch_transition(self, old_epoch, old_last_seq, new_epoch,
                                hello=None):
        """Log the transition and reset the cursor to (new_epoch, 0).

        If the server reset *without* bumping stream_epoch (hello.latest_seq
        < stored last_seq, same epoch), the old rows would collide with the
        new ones on (stream_epoch, seq). They are archived under the
        negative pseudo-epoch -<transition id> so nothing is lost and the
        key space is free for the replay."""
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO epoch_transitions (old_epoch, old_last_seq, "
                "new_epoch, hello_json) VALUES (?,?,?,?)",
                (old_epoch, old_last_seq, new_epoch,
                 json.dumps(hello, sort_keys=True) if hello else None))
            if old_epoch is not None and old_epoch == new_epoch:
                archive = -int(cur.lastrowid)
                for table in ("stream_packets", "assay_discoveries"):
                    self.conn.execute(
                        "UPDATE %s SET stream_epoch = ? WHERE "
                        "stream_epoch = ?" % table, (archive, old_epoch))
            self.conn.execute(
                "INSERT OR REPLACE INTO stream_cursor (id, stream_epoch, "
                "last_seq, updated_at) VALUES (1, ?, 0, CURRENT_TIMESTAMP)",
                (new_epoch,))

    def record_gap(self, epoch, from_seq, to_seq, reason, detail=None):
        with self.conn:
            self.conn.execute(
                "INSERT INTO stream_gaps (stream_epoch, from_seq, to_seq, "
                "reason, detail_json) VALUES (?,?,?,?,?)",
                (epoch, from_seq, to_seq, reason,
                 json.dumps(detail, sort_keys=True) if detail else None))

    def record_snapshot(self, epoch, endpoint, payload):
        with self.conn:
            self.conn.execute(
                "INSERT INTO state_snapshots (stream_epoch, endpoint, tick, "
                "payload_json) VALUES (?,?,?,?)",
                (epoch, endpoint, (payload or {}).get("tick"),
                 json.dumps(payload, sort_keys=True)))

    # ------------------------------------------------------------ queries
    def latest_tick(self, epoch=None):
        if epoch is None:
            epoch = self.cursor()[0]
        row = self.conn.execute(
            "SELECT MAX(tick) FROM stream_packets WHERE stream_epoch = ?",
            (epoch,)).fetchone()
        return row[0]

    def latest_telemetry(self, epoch=None):
        """data of the newest telemetry_pulse in the current epoch, or None."""
        if epoch is None:
            epoch = self.cursor()[0]
        row = self.conn.execute(
            "SELECT payload_json FROM stream_packets WHERE stream_epoch = ? "
            "AND kind = 'telemetry_pulse' ORDER BY seq DESC LIMIT 1",
            (epoch,)).fetchone()
        return json.loads(row[0]) if row else None

    def packets(self, kind=None, epoch=None, after_seq=0):
        q = "SELECT stream_epoch, seq, tick, kind, payload_json FROM " \
            "stream_packets WHERE seq > ?"
        args = [after_seq]
        if kind is not None:
            q += " AND kind = ?"
            args.append(kind)
        if epoch is not None:
            q += " AND stream_epoch = ?"
            args.append(epoch)
        q += " ORDER BY stream_epoch, seq"
        return [dict(stream_epoch=r[0], seq=r[1], tick=r[2], kind=r[3],
                     data=json.loads(r[4]))
                for r in self.conn.execute(q, args)]

    # ---------------------------------------------------- daemon support
    def get_dispatch(self, key):
        row = self.conn.execute(
            "SELECT * FROM action_dispatches WHERE idempotency_key = ?",
            (key,)).fetchone()
        return dict(row) if row else None

    def upsert_dispatch(self, key, **fields):
        cols = dict(fields)
        with self.conn:
            if self.get_dispatch(key) is None:
                cols["idempotency_key"] = key
                names = ", ".join(cols)
                qs = ", ".join("?" for _ in cols)
                self.conn.execute(
                    "INSERT INTO action_dispatches (%s) VALUES (%s)"
                    % (names, qs), list(cols.values()))
            elif cols:
                sets = ", ".join("%s = ?" % k for k in cols)
                self.conn.execute(
                    "UPDATE action_dispatches SET %s, updated_at = "
                    "CURRENT_TIMESTAMP WHERE idempotency_key = ?" % sets,
                    list(cols.values()) + [key])

    def pending_dispatches(self):
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM action_dispatches WHERE status = 'queued' "
            "ORDER BY dispatch_tick, idempotency_key")]

    def unclaimed_receipts(self, epoch, min_tick):
        rows = self.conn.execute(
            "SELECT p.seq, p.tick, p.payload_json FROM stream_packets p "
            "WHERE p.stream_epoch = ? AND p.kind = 'action_receipt' "
            "AND p.tick >= ? AND NOT EXISTS (SELECT 1 FROM action_dispatches "
            "d WHERE d.receipt_epoch = p.stream_epoch AND d.receipt_seq = "
            "p.seq) ORDER BY p.seq", (epoch, min_tick)).fetchall()
        return [(r[0], r[1], json.loads(r[2])) for r in rows]

    def get_state(self, mission_id, key, default=None):
        row = self.conn.execute(
            "SELECT value_json FROM mission_state WHERE mission_id = ? AND "
            "key = ?", (mission_id, key)).fetchone()
        return json.loads(row[0]) if row else default

    def set_state(self, mission_id, key, value):
        with self.conn:
            self.conn.execute(
                "INSERT OR REPLACE INTO mission_state (mission_id, key, "
                "value_json, updated_at) VALUES (?,?,?,CURRENT_TIMESTAMP)",
                (mission_id, key, json.dumps(value, sort_keys=True)))

