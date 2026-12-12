"""SQLite (WAL) ledger. Primary key (stream_epoch, seq) keeps ingestion idempotent across reconnects/backfills."""
from __future__ import annotations

import json
import sqlite3

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS stream_cursor (id INTEGER PRIMARY KEY CHECK (id=1), stream_epoch INTEGER NOT NULL,
  last_seq INTEGER NOT NULL, updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS stream_packets (stream_epoch INTEGER NOT NULL, seq INTEGER NOT NULL, tick INTEGER NOT NULL,
  kind TEXT NOT NULL, payload_json TEXT NOT NULL, received_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (stream_epoch, seq));
CREATE INDEX IF NOT EXISTS idx_packets_kind_tick ON stream_packets (kind, tick DESC);
CREATE TABLE IF NOT EXISTS epoch_log (id INTEGER PRIMARY KEY AUTOINCREMENT, old_epoch INTEGER, new_epoch INTEGER,
  note TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS gaps (id INTEGER PRIMARY KEY AUTOINCREMENT, stream_epoch INTEGER, from_seq INTEGER,
  evicted_before_seq INTEGER, at TEXT DEFAULT CURRENT_TIMESTAMP);
-- projections
CREATE TABLE IF NOT EXISTS telemetry_ticks (tick INTEGER PRIMARY KEY, cash REAL, credit_debt REAL, beamed_rev REAL,
  compute_rev REAL, weather_json TEXT, in_transit INTEGER, queue_len INTEGER);
CREATE TABLE IF NOT EXISTS assemblies_latest (assembly_id TEXT PRIMARY KEY, tick INTEGER, label TEXT, node_id TEXT,
  link_tier TEXT, in_transit INTEGER, health REAL, fuel_t REAL, bus_temp_k REAL, has_fault INTEGER, payload_json TEXT);
CREATE TABLE IF NOT EXISTS receipts (stream_epoch INTEGER, seq INTEGER, tick INTEGER, ok INTEGER, summary TEXT,
  created_id TEXT, command_id TEXT, execute_tick INTEGER, payload_json TEXT, PRIMARY KEY (stream_epoch, seq));
CREATE TABLE IF NOT EXISTS commands_queued (command_id TEXT PRIMARY KEY, target_node TEXT, queued_tick INTEGER,
  queued_for_pass_tick INTEGER, execute_tick INTEGER);
CREATE TABLE IF NOT EXISTS flight_logs (flight_id TEXT PRIMARY KEY, tick INTEGER, assembly_id TEXT, phase TEXT,
  outcome TEXT, diagnostic TEXT, achieved_apoapsis_m REAL, achieved_periapsis_m REAL, booster_recovered INTEGER,
  payload_json TEXT);
CREATE TABLE IF NOT EXISTS geoscan_cells (body_id TEXT, lat_deg REAL, lon_deg REAL, scanned_tick INTEGER,
  noise_sigma REAL, grades_json TEXT, terrain_slope_deg REAL, boulder_hazard REAL, horizon_sun_mask REAL,
  PRIMARY KEY (body_id, lat_deg, lon_deg, scanned_tick));
CREATE TABLE IF NOT EXISTS assays (node_id TEXT, survey_level INTEGER, tick INTEGER, payload_json TEXT,
  PRIMARY KEY (node_id, survey_level));
CREATE TABLE IF NOT EXISTS order_fills (fill_id TEXT PRIMARY KEY, tick INTEGER, node_id TEXT, commodity TEXT,
  buyer_id TEXT, seller_id TEXT, price REAL, quantity REAL);
CREATE TABLE IF NOT EXISTS events (stream_epoch INTEGER, seq INTEGER, tick INTEGER, severity TEXT, category TEXT,
  message TEXT, PRIMARY KEY (stream_epoch, seq));
CREATE TABLE IF NOT EXISTS dms (msg_id TEXT PRIMARY KEY, tick INTEGER, sender_id TEXT, topic TEXT, body TEXT);
-- gate / ledger
CREATE TABLE IF NOT EXISTS intents (intent_id INTEGER PRIMARY KEY AUTOINCREMENT, proposal_id TEXT, idempotency_key TEXT UNIQUE,
  actions_json TEXT NOT NULL, mode TEXT, verdict_json TEXT, http_status INTEGER, http_body_json TEXT, status TEXT,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS qualification_runs (run_id INTEGER PRIMARY KEY AUTOINCREMENT, program_sha TEXT, kind TEXT,
  params_json TEXT, result_json TEXT, pass INTEGER, cost_usd REAL, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS missions (mission_id TEXT PRIMARY KEY, kind TEXT, state TEXT, spec_json TEXT,
  updated_tick INTEGER, updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS mission_transitions (id INTEGER PRIMARY KEY AUTOINCREMENT, mission_id TEXT, from_state TEXT,
  to_state TEXT, evidence_json TEXT, tick INTEGER, at TEXT DEFAULT CURRENT_TIMESTAMP);
"""


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10, isolation_level=None, check_same_thread=False)  # autocommit; explicit BEGIN where needed
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def get_cursor(conn: sqlite3.Connection) -> tuple[int, int]:
    row = conn.execute("SELECT stream_epoch, last_seq FROM stream_cursor WHERE id=1").fetchone()
    return (row[0], row[1]) if row else (0, 0)


def set_cursor(conn: sqlite3.Connection, epoch: int, seq: int) -> None:
    conn.execute("INSERT INTO stream_cursor (id, stream_epoch, last_seq, updated_at) VALUES (1, ?, ?, CURRENT_TIMESTAMP) "
                 "ON CONFLICT(id) DO UPDATE SET stream_epoch=excluded.stream_epoch, last_seq=excluded.last_seq, "
                 "updated_at=CURRENT_TIMESTAMP", (epoch, seq))


def _project(conn: sqlite3.Connection, epoch: int, seq: int, tick: int, kind: str, d: dict) -> None:
    if kind == "telemetry_pulse":
        conn.execute("INSERT OR REPLACE INTO telemetry_ticks VALUES (?,?,?,?,?,?,?,?)",
                     (d.get("tick", tick), d.get("cash"), d.get("credit_debt"), d.get("beamed_power_revenue_usd"),
                      d.get("orbital_compute_revenue_usd"), json.dumps(d.get("home_weather")),
                      d.get("in_transit_count"), d.get("command_queue_len")))
        for a in d.get("assemblies", []) or []:
            conn.execute("INSERT OR REPLACE INTO assemblies_latest VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                         (a.get("assembly_id"), tick, a.get("label"), a.get("node_id"), a.get("link_tier"),
                          int(bool(a.get("in_transit"))), a.get("health"), a.get("fuel_t"), a.get("bus_temp_k"),
                          int(bool(a.get("has_fault") or a.get("fault_flag"))), json.dumps(a)))
    elif kind == "action_receipt":
        conn.execute("INSERT OR IGNORE INTO receipts VALUES (?,?,?,?,?,?,?,?,?)",
                     (epoch, seq, tick, int(bool(d.get("ok"))), d.get("summary"), d.get("created_id"),
                      d.get("command_id"), d.get("execute_tick"), json.dumps(d)))
    elif kind == "command_queued":
        conn.execute("INSERT OR REPLACE INTO commands_queued VALUES (?,?,?,?,?)",
                     (d.get("command_id"), d.get("target_node"), d.get("queued_tick"),
                      d.get("queued_for_pass_tick"), d.get("execute_tick")))
    elif kind == "flight_playback":
        conn.execute("INSERT OR REPLACE INTO flight_logs VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (d.get("id"), d.get("tick", tick), d.get("assembly_id"), d.get("phase"), d.get("outcome"),
                      d.get("diagnostic", ""), d.get("achieved_apoapsis_m"), d.get("achieved_periapsis_m"),
                      int(bool(d.get("booster_recovered"))), json.dumps(d)))
    elif kind == "recon_geoscan":
        for c in d.get("cells", []) or []:
            conn.execute("INSERT OR REPLACE INTO geoscan_cells VALUES (?,?,?,?,?,?,?,?,?)",
                         (c.get("body_id"), c.get("lat_deg"), c.get("lon_deg"), c.get("scanned_tick"),
                          c.get("noise_sigma"), json.dumps(c.get("grades")), c.get("terrain_slope_deg"),
                          c.get("boulder_hazard"), c.get("horizon_sun_mask")))
    elif kind == "assay_discovery":
        conn.execute("INSERT OR REPLACE INTO assays VALUES (?,?,?,?)",
                     (d.get("node_id"), d.get("survey_level"), tick, json.dumps(d)))
    elif kind == "order_fill":
        conn.execute("INSERT OR IGNORE INTO order_fills VALUES (?,?,?,?,?,?,?,?)",
                     (d.get("id"), d.get("tick", tick), d.get("node_id"), d.get("commodity"), d.get("buyer_id"),
                      d.get("seller_id"), d.get("price"), d.get("quantity")))
    elif kind == "event":
        conn.execute("INSERT OR IGNORE INTO events VALUES (?,?,?,?,?,?)",
                     (epoch, seq, d.get("tick", tick), d.get("severity"), d.get("category"), d.get("message")))
    elif kind == "dm_received":
        conn.execute("INSERT OR IGNORE INTO dms VALUES (?,?,?,?,?)",
                     (d.get("id"), d.get("tick", tick), d.get("sender_id"), d.get("topic"), d.get("body")))


def persist_packet(conn: sqlite3.Connection, epoch: int, pkt: dict) -> int:
    """Atomically store raw packet + projection + cursor. Returns seq."""
    seq, tick, kind, data = int(pkt["seq"]), int(pkt.get("tick", 0)), pkt["kind"], pkt.get("data") or {}
    conn.execute("BEGIN")
    try:
        cur = conn.execute("INSERT OR IGNORE INTO stream_packets (stream_epoch, seq, tick, kind, payload_json) "
                           "VALUES (?,?,?,?,?)", (epoch, seq, tick, kind, json.dumps(data)))
        if cur.rowcount:
            _project(conn, epoch, seq, tick, kind, data)
        prev_epoch, prev_seq = get_cursor(conn)
        if epoch != prev_epoch or seq > prev_seq:
            set_cursor(conn, epoch, seq if epoch != prev_epoch else max(seq, prev_seq))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return seq
