"""Org loop + portal as its own process:  python3 -m ground_segment.org.app

SHADOW ONLY. It holds no simulator credentials and has no dispatcher: it reads the recorder's ledger, keeps all
org state in its own PostgreSQL schema (`bm_org`), and serves a read-only portal. With no DATABASE_URL it runs
against a local SQLite ledger (DB_PATH) for development.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import time
from datetime import datetime, timezone

import uvicorn
from fastapi import Header, HTTPException

from ..config import load_settings
from ..db import GroundStore
from ..log import log_event
from . import autonomy, execute, guidance, strategist, workers
from .agents import Company
from .driver import LaunchDriver
from .llm import DIRECTIVE_KEY, Brain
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
    guidance.init(org)
    # one-off tidy: close follow-up tasks that were only about other overdue notices
    ledger._execute("UPDATE org_tasks SET status='done' WHERE status='open' AND task_id LIKE ?", ("att:task_overdue%",))
    ledger._execute("UPDATE org_attention SET status='handled' WHERE status='open' AND item_id LIKE ?", ("task_overdue:att:%",))
    company = Company(org)
    executor = execute.Executor.from_env(org)
    driver = LaunchDriver(org, ledger, os.getenv("GROUND_SEGMENT_URL", ""), os.getenv("GROUND_SEGMENT_KEY", ""),
                          os.getenv("SWARM_WRITE_KEY", ""))
    loop_info = {"pulses": 0, "last_pulse_at": None, "started_at": datetime.now(timezone.utc).isoformat(),
                 "llm_calls": 0, "llm_usd": 0.0, "pulse_seconds": PULSE_S, "last_error": "", "active": False}
    state = {"facts": {}}
    key = os.getenv("ANTHROPIC_API_KEY", "")
    brain = None
    if key and key != "placeholder" and os.getenv("ORG_LLM") == "on":
        brain = Brain(key, ledger, cap_usd=float(os.getenv("ORG_LLM_CAP_USD", "3")),
                      review_seconds=float(os.getenv("ORG_LLM_REVIEW_SECONDS", "240")))

    def get_snapshot() -> dict:
        info = dict(loop_info)
        info["last_pulse_s_ago"] = None if loop_info["last_pulse_at"] is None else round(time.monotonic() - loop_info["last_pulse_at"], 1)
        info.pop("last_pulse_at")
        if brain is not None:
            info["llm"] = brain.stats()
            info["llm_calls"], info["llm_usd"] = info["llm"]["calls"], round(info["llm"]["usd"], 4)
            directive = ledger.get_cache(DIRECTIVE_KEY)
            if directive:
                info["ceo_directive"] = directive["data"]
        tick = int(state["facts"].get("tick") or 0)
        try:
            info["workers"] = workers.recent(org, 20)
            info["worker_counts"] = workers.counts(org)
        except Exception:  # noqa: BLE001 - the portal must never break
            pass
        info["guidance"] = [{k: g.get(k) for k in ("recipient", "author", "text", "tick")} for g in guidance.active(org, tick)]
        info["guidance_form"] = bool(os.getenv("ORG_BOARD_KEY"))
        info["execute_mode"] = executor.mode
        info["autonomy"] = autonomy.state(ledger)
        info["rules"] = [{k: r.get(k) for k in ("rule_id", "title", "text", "blocking", "waived", "waived_by", "applies_to", "evidence")}
                         for r in strategist.rules(org, tick)]
        info["launch_driver"] = {k: v for k, v in driver.state().items() if k in ("status", "detail", "mission_id", "stage", "assembly_id", "history")}
        info["executions"] = [{k: x.get(k) for k in ("execution_id", "decision_id", "status", "detail", "tick")}
                              for x in execute.executions(org, 20)]
        au = info["autonomy"]   # the banner states what the system will really do, not a fixed label
        if au.get("halted"):
            mode = "halted"
        elif au.get("enabled"):
            mode = "autonomous"
        else:
            mode = executor.mode
        return snapshot(org, state["facts"], mode=mode, loop=info)

    web_app = create_app(get_snapshot)
    guidance.routes(web_app, org, lambda: state["facts"].get("tick"))   # POST /guidance needs ORG_BOARD_KEY
    strategist.routes(web_app, org, lambda: state["facts"].get("tick"))   # POST /rules/<id>/waive (board key)
    autonomy.routes(web_app, ledger)                                    # POST /autonomy: the on/off switch (board key)

    @web_app.post("/decisions/{decision_id}/approve")
    async def approve_decision(decision_id: str, x_board_key: str = Header(""), x_approver: str = Header("")) -> dict:
        board_key = os.getenv("ORG_BOARD_KEY", "")
        if not board_key or not hmac.compare_digest(x_board_key, board_key):
            raise HTTPException(status_code=403, detail="board key required")
        actor = x_approver.strip()[:40]
        if not actor:
            raise HTTPException(status_code=400, detail="X-Approver header (approver name) required")
        result = await executor.approve(decision_id, actor)
        log_event("org", "board_approve", decision_id=decision_id, actor=actor, status=result.get("status"))
        if result.get("detail") in ("not awaiting approval", "decision not found") and not result.get("ok"):
            raise HTTPException(status_code=404 if result["status"] == "unknown" else 409, detail=result["detail"])
        return result

    server = uvicorn.Server(uvicorn.Config(web_app, host=settings.host, port=settings.port,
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
                    if loop_info["pulses"] % 12 == 0:   # about once a minute: learn from recorded failures
                        try:
                            loop_info["strategist"] = strategist.sync(org, ledger, int(facts["tick"]))
                            for w in loop_info["strategist"].get("tripped") or []:
                                org.raise_attention(f"tripwire:{w['code']}:{w['assembly_id']}", "vp_orbital", "high", f"tripwire:{w['code']}",
                                                    f"{w['assembly_id']} shows {w['count']} '{w['code']}' warnings, the pattern seen before past losses",
                                                    int(facts["tick"]))
                        except Exception as exc:  # noqa: BLE001 - a broken strategist must stop launches, not the loop
                            ledger.set_cache(strategist.STATE_KEY, {"last_sync_tick": int(facts["tick"]), "ok": False})
                            log_event("org", "strategist_failed", level="error", error=type(exc).__name__, detail=str(exc)[:200])
                    items = pulse(org, facts)
                    result = company.cycle(facts, items)
                    loop_info.update(company.stats)
                    try:
                        await executor.step(int(facts["tick"]))
                    except Exception as exc:  # noqa: BLE001 - execution trouble must never stop the loop
                        log_event("org", "execute_failed", level="error", error=type(exc).__name__, detail=str(exc)[:200])
                    try:
                        await driver.step(facts)
                    except Exception as exc:  # noqa: BLE001 - a driver fault halts autonomy rather than the loop
                        autonomy.halt(ledger, f"launch driver error: {type(exc).__name__}")
                        log_event("org", "driver_failed", level="error", error=type(exc).__name__, detail=str(exc)[:200])
                    if items or len(result["did"]) > 0:
                        log_event("org", "cycle", tick=facts.get("tick"), new_items=[i["key"] for i in items], did=result["did"])
                loop_info["pulses"] += 1
                loop_info["last_pulse_at"] = time.monotonic()
                loop_info["last_error"] = ""
            except Exception as exc:  # noqa: BLE001 - the loop must survive any single bad cycle
                loop_info["last_error"] = type(exc).__name__
                log_event("org", "cycle_failed", level="error", error=type(exc).__name__, detail=str(exc)[:200])
            await asyncio.sleep(max(0.5, PULSE_S - (time.monotonic() - started)))

    async def reviews() -> None:
        # 240 s default keeps Anthropic's 5-minute prompt cache warm between rounds (shared prefix stays a cache read).
        while True:
            await asyncio.sleep(5)
            try:
                if loop_info["active"] and state["facts"].get("tick") and brain.due() and brain.enabled():
                    result = await brain.review(org, state["facts"])
                    log_event("org", "llm_review", calls=result["calls"], usd=round(brain.stats()["usd"], 4),
                              cache_hit_ratio=brain.stats()["cache_hit_ratio"])
            except Exception as exc:  # noqa: BLE001 - reviews are optional and must never crash the process
                log_event("org", "llm_review_failed", level="error", error=type(exc).__name__, detail=str(exc)[:200])

    task = asyncio.create_task(loop())
    review_task = asyncio.create_task(reviews()) if brain is not None else None
    try:
        while not task.done() and not web.done():
            await asyncio.sleep(10)
            if lock is not None:
                lock.execute("SELECT 1")
        await (task if task.done() else web)
    finally:
        server.should_exit = True
        task.cancel()
        if review_task is not None:
            review_task.cancel()
        await asyncio.gather(task, web, *([review_task] if review_task else []), return_exceptions=True)
        ledger.close()
        if lock is not None:
            lock.close()


if __name__ == "__main__":
    asyncio.run(run())
