"""Short-lived worker subagents that a VP spins up (up to llm.MAX_WORKERS_PER_VP per review, run side by side) and closes when the one task is done."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from .world import view

DDL = """CREATE TABLE IF NOT EXISTS org_workers (worker_id TEXT PRIMARY KEY, vp TEXT, role TEXT, task TEXT, status TEXT, result TEXT,
    next_step TEXT, model TEXT, cost_usd REAL, spawned_tick INTEGER, closed_tick INTEGER, created_at TEXT)"""


def init(org) -> None:
    org.db._execute(DDL)


def spawn(org, vp: str, role: str, task: str, tick: int, model: str) -> str:
    init(org)
    wid = "wk_" + uuid.uuid4().hex[:10]
    org.db._execute("INSERT INTO org_workers (worker_id, vp, role, task, status, result, next_step, model, cost_usd, spawned_tick, "
                    "closed_tick, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (wid, vp, role, task[:400], "running", "", "", model, 0.0, int(tick), None,
                     datetime.now(timezone.utc).isoformat()))
    return wid


def close(org, worker_id: str, tick: int, result: str, next_step: str, cost_usd: float, status: str = "closed") -> None:
    org.db._execute("UPDATE org_workers SET status=?, result=?, next_step=?, cost_usd=?, closed_tick=? WHERE worker_id=?",
                    (status, result, next_step, float(cost_usd), int(tick), worker_id))


def recent(org, limit: int = 30) -> list[dict]:
    init(org)
    return org.db._fetchall("SELECT * FROM org_workers ORDER BY spawned_tick DESC, created_at DESC LIMIT ?", (limit,))


def results_for(org, vp: str, limit: int = 3) -> list[dict]:
    init(org)
    rows = org.db._fetchall("SELECT role, task, result, next_step FROM org_workers WHERE vp=? AND status=? "
                            "ORDER BY closed_tick DESC, created_at DESC LIMIT ?", (vp, "closed", limit))
    return [{k: r.get(k) for k in ("role", "task", "result", "next_step")} for r in rows]


def counts(org) -> dict:
    init(org)
    out = {"running": 0, "closed": 0, "failed": 0}
    for r in org.db._fetchall("SELECT status, COUNT(*) AS n FROM org_workers GROUP BY status"):
        if r["status"] in out:
            out[r["status"]] = int(r["n"])
    return out


async def run(brain, org, vp: str, role: str, task: str, facts: dict) -> dict:
    from . import llm   # late import: llm imports this module
    tick = int(facts.get("tick") or 0)
    wid = spawn(org, vp, role, task, tick, llm.WORKER_MODEL)
    ctx = {"task": task[:400], "view": view(vp, facts), "company_rules": llm._rules(org, tick, vp)}
    if role in ("researcher", "auditor"):   # evidence for investigations: this VP's own recent decisions and why they went that way
        ctx["decisions"] = [{"title": d.get("title"), "status": d.get("status"), "delta_nev": d.get("delta_nev"),
                             "verdict": (d.get("memo") or {}).get("verdict"), "tick": d.get("tick")}
                            for d in org.decisions(limit=40) if d.get("proposer") == vp][:6]
    before = brain.totals["worker_usd"]
    out = await brain.call_worker(vp, role, ctx)
    cost = max(0.0, brain.totals["worker_usd"] - before)
    if out is None:
        close(org, wid, tick, "", "", cost, status="failed")
        return {"worker_id": wid, "status": "failed"}
    result, step = str(out.get("result") or "")[:600], str(out.get("next_step") or "")[:300]
    close(org, wid, tick, result, step, cost)
    return {"worker_id": wid, "status": "closed", "result": result, "next_step": step, "cost_usd": cost}
