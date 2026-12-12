"""Azure observer with isolated worker controls, no simulator credentials or dispatcher."""

import asyncio
import json
import os

import psycopg
import uvicorn

from .config import load_settings
from .db import GroundStore
from .log import log_event
from .missions import MissionEngine
from .orchestrator import configured
from .swarm_status import observer_app


class ShadowStore(GroundStore):
    """Read existing telemetry. Keep all worker state in a separate PostgreSQL schema."""

    def init_schema(self):
        if self._fetchone("SELECT current_schema() AS name")["name"] != "swarm_shadow":
            raise RuntimeError("Missing shadow schema isolation")
        self._execute(
            "CREATE TABLE IF NOT EXISTS kv_cache (LIKE public.kv_cache INCLUDING ALL)"
        )
        for name in ("stream_packets", "stream_cursor", "action_directives"):
            self._execute(
                f"CREATE OR REPLACE VIEW {name} AS SELECT * FROM public.{name} OFFSET 0"
            )

    def market_history(self, source, since_tick=0, limit=1):
        # The v2 recorder and main use different payload column names.
        if not self._fetchone("SELECT to_regclass('public.market_snapshots') AS t")[
            "t"
        ]:
            return []

        cursor = self.get_cursor()
        rows = self._fetchall(
            "SELECT tick, to_jsonb(m) AS body FROM public.market_snapshots m "
            "WHERE source=? AND tick>=? AND tick<=? ORDER BY tick DESC LIMIT ?",
            (source, since_tick, cursor["last_tick"], limit),
        )
        epoch = cursor["stream_epoch"]
        for row in rows:
            body = row.pop("body")
            recorded_epoch = body.get("epoch", body.get("stream_epoch"))
            if recorded_epoch is None and body.get("captured_at"):
                # v2 predates epoch tags. Reject snapshots captured before this stream.
                first = self._fetchone(
                    "SELECT received_at FROM stream_packets WHERE stream_epoch=? ORDER BY seq LIMIT 1",
                    (epoch,),
                )
                if not first or body["captured_at"] < first["received_at"]:
                    return []
            elif recorded_epoch != epoch:
                return []
            payload = body.get("payload", body.get("payload_json"))
            row["payload"] = (
                json.loads(payload) if isinstance(payload, str) else payload
            )
        return rows


async def observe():
    settings = load_settings()
    if os.getenv("SWARM_MODE") != "shadow" or settings.spacerace_api_token:
        raise ValueError("Shadow mode only, without game credentials")
    with psycopg.connect(settings.database_url, autocommit=True) as lock:
        lock.execute("CREATE SCHEMA IF NOT EXISTS swarm_shadow")
        os.environ["PGOPTIONS"] = "-c search_path=swarm_shadow"
        store = ShadowStore(settings.database_url)
        try:
            worker = configured(MissionEngine(store), settings)
            if worker is None or worker.live:
                raise RuntimeError("Shadow configuration required")
            active = asyncio.Event()
            server = uvicorn.Server(
                uvicorn.Config(
                    observer_app(
                        store,
                        settings.internal_api_key,
                        worker.model,
                        lambda: active.is_set() and not lock.closed,
                    ),
                    host=settings.host,
                    port=settings.port,
                    access_log=False,
                )
            )
            web = asyncio.create_task(server.serve())

            async def schedule():
                # Serve history during an Azure swap while the previous worker drains.
                while not lock.execute(
                    "SELECT pg_try_advisory_lock(hashtext('buttons-shadow'))"
                ).fetchone()[0]:
                    await asyncio.sleep(2)
                log_event(
                    "shadow",
                    "ready",
                    tick=store.get_cursor()["last_tick"],
                    dispatch=False,
                )
                active.set()
                try:
                    await worker.run()
                finally:
                    active.clear()

            task = asyncio.create_task(schedule())
            try:
                while not task.done() and not web.done():
                    await asyncio.sleep(10)
                    lock.execute("SELECT 1")
                await (task if task.done() else web)
            finally:
                server.should_exit = True
                task.cancel()
                await asyncio.gather(task, web, return_exceptions=True)
        finally:
            store.close()


if __name__ == "__main__":
    asyncio.run(observe())
