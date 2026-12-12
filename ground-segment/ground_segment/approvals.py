"""Only the active live operator may turn a pending decision into a mission."""

import hmac
import json
import os

from decimal import Decimal

from fastapi import Body, Depends, Header, HTTPException

from .audit import AuditLog
from .budget import MICRO, TEAM_USD
from .gate import econ_ok, econ_record, endgame_ok, fresh_pulse, stopped
from .policy import allowed, pause
from .resources import actions, conflicts


def human_required(spec, cost):
    return cost > int(os.getenv("SWARM_APPROVAL_USD", "100000")) or any(
        a.get("kind") == "launch_transit" for a in actions(spec)
    )


def approve(engine, mid, actor):
    from .orchestrator import Proposal

    db = engine.store
    key = "swarm_pending:" + mid
    pending = (db.get_cache(key) or {}).get("data")
    if not pending or pending["status"] != "PROPOSED" or not actor.strip():
        raise ValueError("No pending proposal or approver")
    p = Proposal.model_validate(pending["proposal"])
    epoch = db.get_cursor()["stream_epoch"]
    pulse = fresh_pulse(db, epoch)
    if (
        not allowed(p.spec)
        or p.mid != mid
        or stopped(db)
        or not pulse
        or pulse.get("command_queue_len")
        or not p.eligible(pulse, pending["events"], epoch)
        or conflicts(db, p.spec)
        or engine.get_mission(mid)
    ):
        raise ValueError("Expired, conflicted or no longer eligible")
    if p.trigger == "rfp":
        from .market import market_brief

        rfp = market_brief(db, pulse["tick"]).get("rfps", {})
        if rfp.get("tick") != p.snapshot_tick or actions(p.spec)[0]["rfp_id"] not in {
            r["id"] for r in rfp["facts"]
        }:
            raise ValueError("Bid snapshot changed")
    charges = econ_ok(db, pulse, p)
    if charges is None or not endgame_ok(pulse, p):
        raise ValueError("Budget or match timing changed")
    approval = dict(p.model_dump(), approved_by=actor)
    AuditLog(db).append(
        "swarm", "approval", {"mid": mid, "actor": actor, "tick": pulse["tick"]}
    )
    db.set_cache("approval:" + mid, approval)
    econ_record(db, p, charges)  # a human-approved spend counts against its envelope too
    engine.create_mission(mid, p.spec)
    db.set_cache(key, {"status": "APPROVED", "actor": actor})
    return {"mission_id": mid, "status": "APPROVED"}


def write_key(x_swarm_write_key: str = Header("")):
    key = os.getenv("SWARM_WRITE_KEY", "")
    if (
        not key
        or key == "placeholder"
        or not hmac.compare_digest(key.encode(), x_swarm_write_key.encode())
    ):
        raise HTTPException(403, "Swarm write key required")


def routes(app, db, engine=None):
    @app.post("/swarm/budget", dependencies=[Depends(write_key)])
    async def update_budget(external_usd: Decimal = Body(embed=True, ge=0, le=TEAM_USD)):
        # External spend is cumulative. Do not let a stale update restore credit.
        cfg = (db.get_cache("swarm_runtime") or {}).get("data", {})
        prior = (db.get_cache("swarm_external_usd") or {}).get("data", "0")
        if external_usd < max(Decimal(prior), Decimal(cfg.get("external_floor", "0"))):
            raise HTTPException(409, "External spend cannot decrease")
        db.set_cache("swarm_external_usd", str(external_usd))
        spent = (db.get_cache("swarm_spend") or {}).get("data", 0)
        if external_usd + Decimal(spent) / MICRO >= TEAM_USD * Decimal("0.8"):
            pause(db, "budget")
        return {"external_usd": str(external_usd)}

    @app.post("/swarm/stop", dependencies=[Depends(write_key)])
    async def stop():
        pause(db, "operator")
        return {"paused": True}

    @app.post("/swarm/resume", dependencies=[Depends(write_key)])
    async def resume():
        db.set_cache("swarm_errors", 0)
        db.set_cache("swarm_stop_reason", "")
        db.set_cache("dispatch_stopped", False)
        return {"paused": False}

    @app.get("/swarm/pending", dependencies=[Depends(write_key)])
    def pending():
        rows = db._fetchall(
            "SELECT value_json FROM kv_cache WHERE cache_key LIKE ?",
            ("swarm_pending:%",),
        )
        cursor = db.get_cursor()
        return [
            v
            for row in rows
            if (v := json.loads(row["value_json"]))["status"] == "PROPOSED"
            and v["proposal"]["epoch"] == cursor["stream_epoch"]
            and v["proposal"]["expires_tick"] >= cursor["last_tick"]
        ]

    @app.post("/swarm/approve/{mid}", dependencies=[Depends(write_key)])
    async def submit(
        mid: str, x_approver: str = Header(..., min_length=1, max_length=80)
    ):
        if engine is None or os.getenv("SWARM_MODE") != "live":
            raise HTTPException(409, "Approval disabled outside live mode")
        writer = getattr(app.state, "writer", None)
        if writer is None or not writer.valid():
            raise HTTPException(409, "Not the active writer")
        try:
            return approve(engine, mid, x_approver)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
