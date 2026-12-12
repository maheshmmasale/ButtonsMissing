"""Dual-backend storage layer supporting SQLite WAL (local/VM) and PostgreSQL (Azure Container Apps)."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .log import log_event


SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS stream_cursor (
        id                INTEGER PRIMARY KEY CHECK (id = 1),
        stream_epoch      INTEGER NOT NULL DEFAULT 0,
        last_seq          INTEGER NOT NULL DEFAULT 0,
        last_tick         INTEGER NOT NULL DEFAULT 0,
        company_id        TEXT    NOT NULL DEFAULT '',
        home_spaceport_id TEXT    NOT NULL DEFAULT '',
        eviction_gaps     INTEGER NOT NULL DEFAULT 0,
        updated_at        TEXT    NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stream_packets (
        stream_epoch  INTEGER NOT NULL,
        seq           INTEGER NOT NULL,
        tick          INTEGER NOT NULL,
        kind          TEXT    NOT NULL,
        payload_json  TEXT    NOT NULL,
        received_at   TEXT    NOT NULL,
        PRIMARY KEY (stream_epoch, seq)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_packets_kind_tick
        ON stream_packets (kind, tick DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_packets_tick
        ON stream_packets (tick DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS geoscan_cells (
        body_id            TEXT    NOT NULL,
        lat_deg            DOUBLE PRECISION NOT NULL,
        lon_deg            DOUBLE PRECISION NOT NULL,
        scanned_tick       INTEGER NOT NULL,
        noise_sigma        DOUBLE PRECISION NOT NULL,
        grades_json        TEXT    NOT NULL,
        terrain_slope_deg  DOUBLE PRECISION NOT NULL,
        boulder_hazard     DOUBLE PRECISION NOT NULL,
        horizon_sun_mask   DOUBLE PRECISION NOT NULL,
        co2_atm_available  INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (body_id, lat_deg, lon_deg, scanned_tick)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS assay_discoveries (
        node_id                TEXT    PRIMARY KEY,
        tick                   INTEGER NOT NULL,
        survey_level           INTEGER NOT NULL,
        direct_survey          INTEGER NOT NULL DEFAULT 0,
        revealed_deposits_json TEXT    NOT NULL,
        discovered_quirk       TEXT    NOT NULL DEFAULT '',
        updated_at             TEXT    NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS flight_logs (
        flight_id             TEXT    PRIMARY KEY,
        tick                  INTEGER NOT NULL,
        assembly_id           TEXT    NOT NULL,
        phase                 TEXT    NOT NULL,
        outcome               TEXT    NOT NULL,
        diagnostic            TEXT    NOT NULL,
        achieved_apoapsis_m   DOUBLE PRECISION,
        achieved_periapsis_m  DOUBLE PRECISION,
        booster_recovered     INTEGER NOT NULL DEFAULT 0,
        payload_json          TEXT    NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_flights_assembly_tick
        ON flight_logs (assembly_id, tick DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS action_receipts (
        stream_epoch  INTEGER NOT NULL,
        seq           INTEGER NOT NULL,
        tick          INTEGER NOT NULL,
        ok            INTEGER NOT NULL,
        summary       TEXT    NOT NULL,
        created_id    TEXT    NOT NULL DEFAULT '',
        command_id    TEXT    NOT NULL DEFAULT '',
        payload_json  TEXT    NOT NULL,
        received_at   TEXT    NOT NULL,
        PRIMARY KEY (stream_epoch, seq)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS action_directives (
        idempotency_key     TEXT    PRIMARY KEY,
        mission_id          TEXT    NOT NULL DEFAULT '',
        step_name           TEXT    NOT NULL DEFAULT '',
        status              TEXT    NOT NULL DEFAULT 'PENDING',
        actions_json        TEXT    NOT NULL,
        min_tick            INTEGER NOT NULL DEFAULT 0,
        require_weather     TEXT    NOT NULL DEFAULT '',
        require_assembly_id TEXT    NOT NULL DEFAULT '',
        require_link_tier   TEXT    NOT NULL DEFAULT '',
        queued_count        INTEGER NOT NULL DEFAULT 0,
        deduplicated        INTEGER NOT NULL DEFAULT 0,
        last_error          TEXT    NOT NULL DEFAULT '',
        created_at          TEXT    NOT NULL,
        updated_at          TEXT    NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_directives_status
        ON action_directives (status, created_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS market_snapshots (
        epoch INTEGER NOT NULL, source TEXT NOT NULL, tick INTEGER NOT NULL,
        recorded_at TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY (epoch, source, tick)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS kv_cache (
        cache_key   TEXT PRIMARY KEY,
        value_json  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    )
    """,
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class GroundStore:
    """Thread-safe persistence adapter for SQLite WAL or PostgreSQL."""

    def __init__(self, database_url: str = "", db_path: str = "./data/ground_segment.db") -> None:
        self.database_url = database_url.strip()
        self.db_path = db_path
        self.is_postgres = self.database_url.startswith(("postgres://", "postgresql://"))
        self._lock = threading.RLock()
        self._sqlite_conn: sqlite3.Connection | None = None
        self._pg_pool: Any = None

        if self.is_postgres:
            try:
                from psycopg_pool import ConnectionPool  # type: ignore
            except ImportError as exc:
                raise RuntimeError(
                    "DATABASE_URL is set to PostgreSQL, but psycopg_pool is not installed. "
                    "Run: pip install 'psycopg[binary,pool]'"
                ) from exc
            self._pg_pool = ConnectionPool(
                conninfo=self.database_url,
                min_size=1,
                max_size=6,
                kwargs={"autocommit": False},
            )
        else:
            parent = Path(self.db_path).parent
            if str(parent) and str(parent) != ".":
                os.makedirs(parent, exist_ok=True)
            conn = sqlite3.connect(self.db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            self._sqlite_conn = conn

        self.init_schema()

    @property
    def backend_name(self) -> str:
        return "postgresql" if self.is_postgres else "sqlite_wal"

    def close(self) -> None:
        with self._lock:
            if self._sqlite_conn is not None:
                self._sqlite_conn.close()
                self._sqlite_conn = None
            if self._pg_pool is not None:
                self._pg_pool.close()
                self._pg_pool = None

    def _ph(self, sql: str) -> str:
        """Convert ? placeholders to %s when running against PostgreSQL."""
        if self.is_postgres:
            return sql.replace("?", "%s")
        return sql

    def _drop_legacy_market_table(self, columns: set[str]) -> bool:
        """An early recorder used market_snapshots(source,tick,captured_at,payload_json). Its shape is
        incompatible with the ledger schema and CREATE TABLE IF NOT EXISTS would keep it, so drop it."""
        return "captured_at" in columns and "epoch" not in columns

    def init_schema(self) -> None:
        now = _utc_now()
        if self.is_postgres:
            with self._pg_pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name = 'market_snapshots'"
                    )
                    if self._drop_legacy_market_table({r[0] for r in cur.fetchall()}):
                        log_event("db", "dropping_legacy_market_snapshots", level="warning")
                        cur.execute("DROP TABLE market_snapshots")
                    for stmt in SCHEMA_STATEMENTS:
                        cur.execute(stmt)
                    cur.execute(
                        """
                        INSERT INTO stream_cursor (id, stream_epoch, last_seq, last_tick, updated_at)
                        VALUES (1, 0, 0, 0, %s)
                        ON CONFLICT (id) DO NOTHING
                        """,
                        (now,),
                    )
                conn.commit()
        else:
            with self._lock:
                assert self._sqlite_conn is not None
                with self._sqlite_conn:
                    cols = {r[1] for r in self._sqlite_conn.execute("PRAGMA table_info(market_snapshots)")}
                    if self._drop_legacy_market_table(cols):
                        log_event("db", "dropping_legacy_market_snapshots", level="warning")
                        self._sqlite_conn.execute("DROP TABLE market_snapshots")
                    for stmt in SCHEMA_STATEMENTS:
                        self._sqlite_conn.execute(stmt)
                    self._sqlite_conn.execute(
                        """
                        INSERT OR IGNORE INTO stream_cursor (id, stream_epoch, last_seq, last_tick, updated_at)
                        VALUES (1, 0, 0, 0, ?)
                        """,
                        (now,),
                    )

    def _fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        query = self._ph(sql)
        if self.is_postgres:
            from psycopg.rows import dict_row  # type: ignore

            with self._pg_pool.connection() as conn:
                with conn.cursor(row_factory=dict_row) as cur:
                    cur.execute(query, params)
                    return [dict(r) for r in cur.fetchall()]
        with self._lock:
            assert self._sqlite_conn is not None
            cur = self._sqlite_conn.execute(query, params)
            return [dict(r) for r in cur.fetchall()]

    def _fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self._fetchall(sql, params)
        return rows[0] if rows else None

    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        query = self._ph(sql)
        if self.is_postgres:
            with self._pg_pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(query, params)
                conn.commit()
            return
        with self._lock:
            assert self._sqlite_conn is not None
            with self._sqlite_conn:
                self._sqlite_conn.execute(query, params)

    # ------------------------------------------------------------------
    # Stream cursor & packet persistence
    # ------------------------------------------------------------------

    def get_cursor(self) -> dict[str, Any]:
        row = self._fetchone("SELECT * FROM stream_cursor WHERE id = 1")
        if row:
            return row
        return {
            "id": 1,
            "stream_epoch": 0,
            "last_seq": 0,
            "last_tick": 0,
            "company_id": "",
            "home_spaceport_id": "",
            "eviction_gaps": 0,
            "updated_at": _utc_now(),
        }

    def reset_epoch(
        self,
        new_epoch: int,
        current_tick: int = 0,
        company_id: str = "",
        home_spaceport_id: str = "",
    ) -> None:
        self._execute(
            """
            UPDATE stream_cursor
               SET stream_epoch = ?,
                   last_seq = 0,
                   last_tick = CASE WHEN ? > 0 THEN ? ELSE last_tick END,
                   company_id = CASE WHEN ? <> '' THEN ? ELSE company_id END,
                   home_spaceport_id = CASE WHEN ? <> '' THEN ? ELSE home_spaceport_id END,
                   updated_at = ?
             WHERE id = 1
            """,
            (
                new_epoch,
                current_tick,
                current_tick,
                company_id,
                company_id,
                home_spaceport_id,
                home_spaceport_id,
                _utc_now(),
            ),
        )

    def update_hello_metadata(self, company_id: str, home_spaceport_id: str, current_tick: int) -> None:
        self._execute(
            """
            UPDATE stream_cursor
               SET company_id = CASE WHEN ? <> '' THEN ? ELSE company_id END,
                   home_spaceport_id = CASE WHEN ? <> '' THEN ? ELSE home_spaceport_id END,
                   last_tick = CASE WHEN ? > last_tick THEN ? ELSE last_tick END,
                   updated_at = ?
             WHERE id = 1
            """,
            (company_id, company_id, home_spaceport_id, home_spaceport_id, current_tick, current_tick, _utc_now()),
        )

    def record_eviction_gap(self) -> None:
        self._execute(
            "UPDATE stream_cursor SET eviction_gaps = eviction_gaps + 1, updated_at = ? WHERE id = 1",
            (_utc_now(),),
        )

    def persist_packet(self, epoch: int, pkt: dict[str, Any]) -> int:
        """Atomically persist any of the 9 CompanyStreamPacket kinds and advance stream_cursor."""
        seq = int(pkt["seq"])
        tick = int(pkt.get("tick", 0))
        kind = str(pkt["kind"])
        data = pkt.get("data") or {}
        now = _utc_now()
        payload_str = json.dumps(data)

        if self.is_postgres:
            with self._pg_pool.connection() as conn:
                with conn.cursor() as cur:
                    self._persist_packet_tx_pg(cur, epoch, seq, tick, kind, data, payload_str, now)
                conn.commit()
        else:
            with self._lock:
                assert self._sqlite_conn is not None
                with self._sqlite_conn:
                    self._persist_packet_tx_sqlite(self._sqlite_conn, epoch, seq, tick, kind, data, payload_str, now)
        return seq

    def _persist_packet_tx_sqlite(
        self,
        conn: sqlite3.Connection,
        epoch: int,
        seq: int,
        tick: int,
        kind: str,
        data: dict[str, Any],
        payload_str: str,
        now: str,
    ) -> None:
        conn.execute(
            """
            INSERT OR IGNORE INTO stream_packets (stream_epoch, seq, tick, kind, payload_json, received_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (epoch, seq, tick, kind, payload_str, now),
        )
        if kind == "telemetry_pulse":
            conn.execute(
                "INSERT OR REPLACE INTO kv_cache (cache_key, value_json, updated_at) VALUES ('latest_telemetry', ?, ?)",
                (payload_str, now),
            )
        elif kind == "recon_geoscan":
            body_default = data.get("body_id", "")
            for cell in data.get("cells", []):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO geoscan_cells
                        (body_id, lat_deg, lon_deg, scanned_tick, noise_sigma, grades_json,
                         terrain_slope_deg, boulder_hazard, horizon_sun_mask, co2_atm_available)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cell.get("body_id") or body_default,
                        float(cell["lat_deg"]),
                        float(cell["lon_deg"]),
                        int(cell.get("scanned_tick", tick)),
                        float(cell.get("noise_sigma", 0.0)),
                        json.dumps(cell.get("grades", {})),
                        float(cell.get("terrain_slope_deg", 0.0)),
                        float(cell.get("boulder_hazard", 0.0)),
                        float(cell.get("horizon_sun_mask", 0.0)),
                        1 if cell.get("co2_atm_available") else 0,
                    ),
                )
        elif kind == "assay_discovery":
            conn.execute(
                """
                INSERT OR REPLACE INTO assay_discoveries
                    (node_id, tick, survey_level, direct_survey, revealed_deposits_json, discovered_quirk, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(data.get("node_id", "")),
                    tick,
                    int(data.get("survey_level", 0)),
                    1 if data.get("direct_survey") else 0,
                    json.dumps(data.get("revealed_deposits", {})),
                    str(data.get("discovered_quirk") or ""),
                    now,
                ),
            )
        elif kind == "flight_playback":
            conn.execute(
                """
                INSERT OR REPLACE INTO flight_logs
                    (flight_id, tick, assembly_id, phase, outcome, diagnostic,
                     achieved_apoapsis_m, achieved_periapsis_m, booster_recovered, payload_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(data["id"]),
                    int(data.get("tick", tick)),
                    str(data.get("assembly_id", "")),
                    str(data.get("phase", "")),
                    str(data.get("outcome", "")),
                    str(data.get("diagnostic", "")),
                    data.get("achieved_apoapsis_m"),
                    data.get("achieved_periapsis_m"),
                    1 if data.get("booster_recovered") else 0,
                    payload_str,
                ),
            )
        elif kind == "action_receipt":
            conn.execute(
                """
                INSERT OR REPLACE INTO action_receipts
                    (stream_epoch, seq, tick, ok, summary, created_id, command_id, payload_json, received_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    epoch,
                    seq,
                    int(data.get("tick", tick)),
                    1 if data.get("ok") else 0,
                    str(data.get("summary", "")),
                    str(data.get("created_id") or ""),
                    str(data.get("command_id") or ""),
                    payload_str,
                    now,
                ),
            )

        conn.execute(
            """
            UPDATE stream_cursor
               SET stream_epoch = ?,
                   last_seq = CASE WHEN stream_epoch = ? AND last_seq > ? THEN last_seq ELSE ? END,
                   last_tick = CASE WHEN ? > last_tick THEN ? ELSE last_tick END,
                   updated_at = ?
             WHERE id = 1
            """,
            (epoch, epoch, seq, seq, tick, tick, now),
        )

    def _persist_packet_tx_pg(
        self,
        cur: Any,
        epoch: int,
        seq: int,
        tick: int,
        kind: str,
        data: dict[str, Any],
        payload_str: str,
        now: str,
    ) -> None:
        cur.execute(
            """
            INSERT INTO stream_packets (stream_epoch, seq, tick, kind, payload_json, received_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (stream_epoch, seq) DO NOTHING
            """,
            (epoch, seq, tick, kind, payload_str, now),
        )
        if kind == "telemetry_pulse":
            cur.execute(
                """
                INSERT INTO kv_cache (cache_key, value_json, updated_at)
                VALUES ('latest_telemetry', %s, %s)
                ON CONFLICT (cache_key) DO UPDATE
                   SET value_json = EXCLUDED.value_json, updated_at = EXCLUDED.updated_at
                """,
                (payload_str, now),
            )
        elif kind == "recon_geoscan":
            body_default = data.get("body_id", "")
            for cell in data.get("cells", []):
                cur.execute(
                    """
                    INSERT INTO geoscan_cells
                        (body_id, lat_deg, lon_deg, scanned_tick, noise_sigma, grades_json,
                         terrain_slope_deg, boulder_hazard, horizon_sun_mask, co2_atm_available)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (body_id, lat_deg, lon_deg, scanned_tick) DO UPDATE SET
                        noise_sigma = EXCLUDED.noise_sigma,
                        grades_json = EXCLUDED.grades_json,
                        terrain_slope_deg = EXCLUDED.terrain_slope_deg,
                        boulder_hazard = EXCLUDED.boulder_hazard,
                        horizon_sun_mask = EXCLUDED.horizon_sun_mask,
                        co2_atm_available = EXCLUDED.co2_atm_available
                    """,
                    (
                        cell.get("body_id") or body_default,
                        float(cell["lat_deg"]),
                        float(cell["lon_deg"]),
                        int(cell.get("scanned_tick", tick)),
                        float(cell.get("noise_sigma", 0.0)),
                        json.dumps(cell.get("grades", {})),
                        float(cell.get("terrain_slope_deg", 0.0)),
                        float(cell.get("boulder_hazard", 0.0)),
                        float(cell.get("horizon_sun_mask", 0.0)),
                        1 if cell.get("co2_atm_available") else 0,
                    ),
                )
        elif kind == "assay_discovery":
            cur.execute(
                """
                INSERT INTO assay_discoveries
                    (node_id, tick, survey_level, direct_survey, revealed_deposits_json, discovered_quirk, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (node_id) DO UPDATE SET
                    tick = EXCLUDED.tick,
                    survey_level = EXCLUDED.survey_level,
                    direct_survey = EXCLUDED.direct_survey,
                    revealed_deposits_json = EXCLUDED.revealed_deposits_json,
                    discovered_quirk = EXCLUDED.discovered_quirk,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    str(data.get("node_id", "")),
                    tick,
                    int(data.get("survey_level", 0)),
                    1 if data.get("direct_survey") else 0,
                    json.dumps(data.get("revealed_deposits", {})),
                    str(data.get("discovered_quirk") or ""),
                    now,
                ),
            )
        elif kind == "flight_playback":
            cur.execute(
                """
                INSERT INTO flight_logs
                    (flight_id, tick, assembly_id, phase, outcome, diagnostic,
                     achieved_apoapsis_m, achieved_periapsis_m, booster_recovered, payload_json)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (flight_id) DO UPDATE SET
                    tick = EXCLUDED.tick,
                    outcome = EXCLUDED.outcome,
                    diagnostic = EXCLUDED.diagnostic,
                    achieved_apoapsis_m = EXCLUDED.achieved_apoapsis_m,
                    achieved_periapsis_m = EXCLUDED.achieved_periapsis_m,
                    booster_recovered = EXCLUDED.booster_recovered,
                    payload_json = EXCLUDED.payload_json
                """,
                (
                    str(data["id"]),
                    int(data.get("tick", tick)),
                    str(data.get("assembly_id", "")),
                    str(data.get("phase", "")),
                    str(data.get("outcome", "")),
                    str(data.get("diagnostic", "")),
                    data.get("achieved_apoapsis_m"),
                    data.get("achieved_periapsis_m"),
                    1 if data.get("booster_recovered") else 0,
                    payload_str,
                ),
            )
        elif kind == "action_receipt":
            cur.execute(
                """
                INSERT INTO action_receipts
                    (stream_epoch, seq, tick, ok, summary, created_id, command_id, payload_json, received_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (stream_epoch, seq) DO UPDATE SET
                    ok = EXCLUDED.ok,
                    summary = EXCLUDED.summary,
                    payload_json = EXCLUDED.payload_json
                """,
                (
                    epoch,
                    seq,
                    int(data.get("tick", tick)),
                    1 if data.get("ok") else 0,
                    str(data.get("summary", "")),
                    str(data.get("created_id") or ""),
                    str(data.get("command_id") or ""),
                    payload_str,
                    now,
                ),
            )

        cur.execute(
            """
            UPDATE stream_cursor
               SET stream_epoch = %s,
                   last_seq = CASE WHEN stream_epoch = %s AND last_seq > %s THEN last_seq ELSE %s END,
                   last_tick = CASE WHEN %s > last_tick THEN %s ELSE last_tick END,
                   updated_at = %s
             WHERE id = 1
            """,
            (epoch, epoch, seq, seq, tick, tick, now),
        )

    # ------------------------------------------------------------------
    # Key-value cache (catalog, whoami, latest_telemetry, cold_state)
    # ------------------------------------------------------------------

    def set_cache(self, key: str, value: Any) -> None:
        now = _utc_now()
        payload = json.dumps(value)
        if self.is_postgres:
            self._execute(
                """
                INSERT INTO kv_cache (cache_key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT (cache_key) DO UPDATE
                   SET value_json = EXCLUDED.value_json, updated_at = EXCLUDED.updated_at
                """,
                (key, payload, now),
            )
        else:
            self._execute(
                "INSERT OR REPLACE INTO kv_cache (cache_key, value_json, updated_at) VALUES (?, ?, ?)",
                (key, payload, now),
            )

    def get_cache(self, key: str) -> dict[str, Any] | None:
        row = self._fetchone("SELECT value_json, updated_at FROM kv_cache WHERE cache_key = ?", (key,))
        if not row:
            return None
        return {"data": json.loads(row["value_json"]), "updated_at": row["updated_at"]}

    # ------------------------------------------------------------------
    # Directives & idempotent action ledger
    # ------------------------------------------------------------------

    def enqueue_directive(
        self,
        idempotency_key: str,
        actions: list[dict[str, Any]],
        mission_id: str = "",
        step_name: str = "",
        min_tick: int = 0,
        require_weather: str = "",
        require_assembly_id: str = "",
        require_link_tier: str = "",
    ) -> dict[str, Any]:
        now = _utc_now()
        actions_str = json.dumps(actions)
        if self.is_postgres:
            self._execute(
                """
                INSERT INTO action_directives
                    (idempotency_key, mission_id, step_name, status, actions_json,
                     min_tick, require_weather, require_assembly_id, require_link_tier, created_at, updated_at)
                VALUES (?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (idempotency_key) DO NOTHING
                """,
                (
                    idempotency_key,
                    mission_id,
                    step_name,
                    actions_str,
                    min_tick,
                    require_weather,
                    require_assembly_id,
                    require_link_tier,
                    now,
                    now,
                ),
            )
        else:
            self._execute(
                """
                INSERT OR IGNORE INTO action_directives
                    (idempotency_key, mission_id, step_name, status, actions_json,
                     min_tick, require_weather, require_assembly_id, require_link_tier, created_at, updated_at)
                VALUES (?, ?, ?, 'PENDING', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    idempotency_key,
                    mission_id,
                    step_name,
                    actions_str,
                    min_tick,
                    require_weather,
                    require_assembly_id,
                    require_link_tier,
                    now,
                    now,
                ),
            )
        row = self._fetchone("SELECT * FROM action_directives WHERE idempotency_key = ?", (idempotency_key,))
        assert row is not None
        row["actions"] = json.loads(row.pop("actions_json"))
        return row

    def list_directives(self, status: str = "", limit: int = 100) -> list[dict[str, Any]]:
        if status:
            rows = self._fetchall(
                "SELECT * FROM action_directives WHERE status = ? ORDER BY created_at ASC LIMIT ?",
                (status, limit),
            )
        else:
            rows = self._fetchall(
                "SELECT * FROM action_directives ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        for r in rows:
            r["actions"] = json.loads(r.pop("actions_json"))
        return rows

    def mark_directive_submitted(self, idempotency_key: str, queued: int, deduplicated: bool) -> None:
        self._execute(
            """
            UPDATE action_directives
               SET status = 'SUBMITTED',
                   queued_count = ?,
                   deduplicated = ?,
                   last_error = '',
                   updated_at = ?
             WHERE idempotency_key = ?
            """,
            (queued, 1 if deduplicated else 0, _utc_now(), idempotency_key),
        )

    def mark_directive_failed(self, idempotency_key: str, error_msg: str) -> None:
        self._execute(
            """
            UPDATE action_directives
               SET status = 'FAILED',
                   last_error = ?,
                   updated_at = ?
             WHERE idempotency_key = ?
            """,
            (error_msg[:1000], _utc_now(), idempotency_key),
        )

    # ------------------------------------------------------------------
    # Team query helpers ($0 DSN cost)
    # ------------------------------------------------------------------

    def get_packet_counts(self) -> dict[str, int]:
        rows = self._fetchall("SELECT kind, COUNT(*) AS cnt FROM stream_packets GROUP BY kind")
        return {str(r["kind"]): int(r["cnt"]) for r in rows}

    def get_directive_counts(self) -> dict[str, int]:
        rows = self._fetchall("SELECT status, COUNT(*) AS cnt FROM action_directives GROUP BY status")
        return {str(r["status"]): int(r["cnt"]) for r in rows}

    def record_market(self, epoch: int, source: str, data: dict) -> None:
        self._execute(
            "INSERT INTO market_snapshots VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (epoch, source, data["tick"], _utc_now(), json.dumps(data)),
        )

    def market_history(self, source: str, since_tick: int = 0, limit: int = 1) -> list[dict]:
        rows = self._fetchall(
            "SELECT * FROM market_snapshots WHERE epoch=(SELECT stream_epoch FROM stream_cursor WHERE id=1) "
            "AND source=? AND tick>=? ORDER BY tick DESC LIMIT ?", (source, since_tick, limit)
        )
        for row in rows:
            row["payload"] = json.loads(row["payload"])
        return rows

    def query_packets(self, kind: str = "", since_tick: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 1000))
        if kind:
            rows = self._fetchall(
                """
                SELECT stream_epoch, seq, tick, kind, payload_json, received_at
                  FROM stream_packets
                 WHERE kind = ? AND tick >= ?
                 ORDER BY stream_epoch DESC, seq DESC
                 LIMIT ?
                """,
                (kind, since_tick, limit),
            )
        else:
            rows = self._fetchall(
                """
                SELECT stream_epoch, seq, tick, kind, payload_json, received_at
                  FROM stream_packets
                 WHERE tick >= ?
                 ORDER BY stream_epoch DESC, seq DESC
                 LIMIT ?
                """,
                (since_tick, limit),
            )
        for r in rows:
            r["data"] = json.loads(r.pop("payload_json"))
        return rows

    def market_counts(self) -> dict[str, int]:
        rows = self._fetchall("SELECT source, COUNT(*) AS cnt FROM market_snapshots GROUP BY source")
        return {str(r["source"]): int(r["cnt"]) for r in rows}

    def query_flights(self, assembly_id: str = "", outcome: str = "", limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 200))
        clauses = ["1=1"]
        params: list[Any] = []
        if assembly_id:
            clauses.append("assembly_id = ?")
            params.append(assembly_id)
        if outcome:
            clauses.append("outcome = ?")
            params.append(outcome)
        params.append(limit)
        sql = f"""
            SELECT flight_id, tick, assembly_id, phase, outcome, diagnostic,
                   achieved_apoapsis_m, achieved_periapsis_m, booster_recovered
              FROM flight_logs
             WHERE {' AND '.join(clauses)}
             ORDER BY tick DESC
             LIMIT ?
        """
        return self._fetchall(sql, tuple(params))

    def get_flight_detail(self, flight_id: str) -> dict[str, Any] | None:
        row = self._fetchone("SELECT payload_json FROM flight_logs WHERE flight_id = ?", (flight_id,))
        if not row:
            return None
        return json.loads(row["payload_json"])

    def query_geoscans(self, body_id: str = "", limit: int = 200) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 2000))
        if body_id:
            rows = self._fetchall(
                "SELECT * FROM geoscan_cells WHERE body_id = ? ORDER BY scanned_tick DESC LIMIT ?",
                (body_id, limit),
            )
        else:
            rows = self._fetchall(
                "SELECT * FROM geoscan_cells ORDER BY scanned_tick DESC LIMIT ?",
                (limit,),
            )
        for r in rows:
            r["grades"] = json.loads(r.pop("grades_json"))
        return rows

    def query_assays(self) -> list[dict[str, Any]]:
        rows = self._fetchall("SELECT * FROM assay_discoveries ORDER BY tick DESC")
        for r in rows:
            r["revealed_deposits"] = json.loads(r.pop("revealed_deposits_json"))
        return rows

    def query_receipts(self, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 500))
        rows = self._fetchall(
            """
            SELECT stream_epoch, seq, tick, ok, summary, created_id, command_id, payload_json, received_at
              FROM action_receipts
             ORDER BY stream_epoch DESC, seq DESC
             LIMIT ?
            """,
            (limit,),
        )
        for r in rows:
            r["data"] = json.loads(r.pop("payload_json"))
        return rows
