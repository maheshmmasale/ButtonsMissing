"""Org loop + portal as its own process:  python3 -m ground_segment.org.app

SHADOW ONLY. It holds no simulator credentials and has no dispatcher: it reads the recorder's ledger, keeps all
org state in its own PostgreSQL schema (`bm_org`), and serves a read-only portal. With no DATABASE_URL it runs
against a local SQLite ledger (DB_PATH) for development.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timezone

import uvicorn

from ..config import load_settings
from ..db import GroundStore
from ..log import log_event
from .agents import Company
from .portal import create_app, snapshot
from .pulse import pulse
from .store import OrgStore
from .world import build_facts

PULSE_S = float(os.getenv("ORG_PULSE_SECONDS", "5"))
SCHEMA = "bm_org"
LEDGER_VIEWS = ("stream_packets", "stream_cursor", "action_directives", "market_snapshots")


def pg_ledger(database_url: str):
    """Recorder tables as read-only views inside our schema; our own kv_cache and org_* tables live beside them."""
    from ..shadow import ShadowStore

    class OrgLedger(ShadowStore):
        def init_schema(self):
            if self._fetchone("SELECT current_schema() AS name")["name"] != SCHEMA:
                raise RuntimeError("Missing org schema isolation")
            self._execute("CREATE TABLE IF NOT EXISTS kv_cache (LIKE public.kv_cache INCLUDING ALL)")
            for name in LEDGER_VIEWS:
                if self._fetchone("SELECT to_regclass(?) AS t", (f"public.{name}",))["t"]:
                    self._execute(f"CREATE OR REPLACE VIEW {name} AS SELECT * FROM public.{name} OFFSET 0")

        def get_cache(self, key):
            if key != "latest_telemetry":
                return super().get_cache(key)
            row = self._fetchone("SELECT tick, payload_json, received_at FROM stream_packets WHERE kind='telemetry_pulse' "
                                 "AND stream_epoch=(SELECT stream_epoch FROM stream_cursor WHERE id=1) ORDER BY seq DESC LIMIT 1")
            if not row:
                return None
            return {"data": dict(json.loads(row["payload_json"]), tick=row["tick"]), "updated_at": row["received_at"]}

    return OrgLedger(database_url)


async def run() -> None:
    settings = load_settings()
    if settings.spacerace_api_token:
        raise ValueError("The org loop is shadow only: run it without game credentials")
    lock = None
    if settings.database_url:
        import psycopg

        lock = psycopg.connect(settings.database_url, autocommit=True)
        lock.execute(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
        os.environ["PGOPTIONS"] = f"-c search_path={SCHEMA}"
        ledger = pg_ledger(settings.database_url)
    else:
        ledger = GroundStore(db_path=settings.db_path)
    org = OrgStore(ledger)
    company = Company(org)
    loop_info = {"pulses": 0, "last_pulse_at": None, "started_at": datetime.now(timezone.utc).isoformat(),
                 "llm_calls": 0, "llm_usd": 0.0, "pulse_seconds": PULSE_S, "last_error": "", "active": False}
    state = {"facts": {}}

    def get_snapshot() -> dict:
        info = dict(loop_info)
        info["last_pulse_s_ago"] = None if loop_info["last_pulse_at"] is None else round(time.monotonic() - loop_info["last_pulse_at"], 1)
        info.pop("last_pulse_at")
        return snapshot(org, state["facts"], mode="shadow", loop=info)

    server = uvicorn.Server(uvicorn.Config(create_app(get_snapshot), host=settings.host, port=settings.port,
                                           access_log=False, log_level="warning"))
    web = asyncio.create_task(server.serve())

    async def loop() -> None:
        if lock is not None:   # one org loop per database; a second replica only serves the portal
            while not lock.execute("SELECT pg_try_advisory_lock(hashtext('buttons-org'))").fetchone()[0]:
                await asyncio.sleep(2)
        loop_info["active"] = True
        log_event("org", "ready", dispatch=False, pulse_seconds=PULSE_S)
        while True:
            started = time.monotonic()
            try:
                facts = await asyncio.to_thread(build_facts, ledger)
                state["facts"] = facts
                if facts.get("tick"):
                    items = pulse(org, facts)
                    result = company.cycle(facts, items)
                    loop_info.update(company.stats)
                    if items or len(result["did"]) > 0:
                        log_event("org", "cycle", tick=facts.get("tick"), new_items=[i["key"] for i in items], did=result["did"])
                loop_info["pulses"] += 1
                loop_info["last_pulse_at"] = time.monotonic()
                loop_info["last_error"] = ""
            except Exception as exc:  # noqa: BLE001 - the loop must survive any single bad cycle
                loop_info["last_error"] = type(exc).__name__
                log_event("org", "cycle_failed", level="error", error=type(exc).__name__, detail=str(exc)[:200])
            await asyncio.sleep(max(0.5, PULSE_S - (time.monotonic() - started)))

    task = asyncio.create_task(loop())
    try:
        while not task.done() and not web.done():
            await asyncio.sleep(10)
            if lock is not None:
                lock.execute("SELECT 1")
        await (task if task.done() else web)
    finally:
        server.should_exit = True
        task.cancel()
        await asyncio.gather(task, web, return_exceptions=True)
        ledger.close()
        if lock is not None:
            lock.close()


if __name__ == "__main__":
    asyncio.run(run())
