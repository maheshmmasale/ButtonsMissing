"""Autonomy switch and spend guard: one owner switch for autonomous shipping, plus a hard cash guarantee.

State lives in the ledger kv (get_cache/set_cache). Autonomy is OFF by default. While ON it may only spend
within a budget and never below a cash reserve. Only a person (board key) can turn it on or change the budget.
"""

from __future__ import annotations

import hmac
import math
import os
from datetime import datetime, timezone
from typing import Any

from fastapi import Header, HTTPException
from pydantic import BaseModel

KEY = "org_autonomy"
DEFAULT_BUDGET_USD = float(os.getenv("ORG_AUTO_BUDGET_USD", "800000"))
DEFAULT_INCENTIVE_USD = float(os.getenv("ORG_LAUNCH_INCENTIVE_USD", "0"))   # owner-set strategic value of one launch
MAX_INCENTIVE_USD = 2_000_000.0
RESERVE_USD = 1_000_000.0
LOG_MAX = 20


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def state(kv) -> dict:
    raw = kv.get_cache(KEY)
    d = (raw or {}).get("data") if isinstance(raw, dict) else None
    d = d if isinstance(d, dict) else {}
    return {"enabled": bool(d.get("enabled", False)), "by": str(d.get("by", "")), "at": str(d.get("at", "")),
            "budget_usd": float(d.get("budget_usd", DEFAULT_BUDGET_USD)), "spent_usd": float(d.get("spent_usd", 0.0)),
            "halted": str(d.get("halted", "") or ""), "log": list(d.get("log") or [])[-LOG_MAX:],
            "launch_incentive_usd": float(d.get("launch_incentive_usd", DEFAULT_INCENTIVE_USD)),
            "incentive_by": str(d.get("incentive_by", ""))}


def _save(kv, s: dict) -> dict:
    s["log"] = s["log"][-LOG_MAX:]
    kv.set_cache(KEY, s)
    return s


def set_enabled(kv, enabled: bool, by: str) -> dict:
    s = state(kv)
    s.update(enabled=bool(enabled), by=str(by)[:40], at=_now())
    if enabled:
        s["halted"] = ""
    return _save(kv, s)


def set_budget(kv, budget_usd: float, by: str) -> dict:
    b = float(budget_usd)
    if not math.isfinite(b) or b < 0:
        raise ValueError("budget must be a finite number >= 0")
    s = state(kv)
    if b < s["spent_usd"]:
        raise ValueError(f"budget cannot be below the amount already spent (${s['spent_usd']:,.0f})")
    s.update(budget_usd=b, by=str(by)[:40], at=_now())
    return _save(kv, s)


def can_spend(kv, cost_usd: float, cash: float | None, reserve_usd: float = RESERVE_USD) -> tuple[bool, str]:
    s = state(kv)
    if not s["enabled"]:
        return False, "autonomy is off"
    if s["halted"]:
        return False, f"halted: {s['halted']}"
    try:
        cost = float(cost_usd)
    except (TypeError, ValueError):
        return False, "bad cost"
    if not math.isfinite(cost) or cost < 0:
        return False, "bad cost"
    if cash is None:
        return False, "cash unknown"
    try:
        cash_f = float(cash)
    except (TypeError, ValueError):
        return False, "cash unknown"
    if not math.isfinite(cash_f):
        return False, "cash unknown"
    if cash_f - cost < reserve_usd:
        return False, f"would breach the ${reserve_usd:,.0f} reserve"
    if s["spent_usd"] + cost > s["budget_usd"]:
        return False, f"would exceed the autonomy budget (${s['spent_usd']:,.0f} of ${s['budget_usd']:,.0f} used)"
    return True, "ok"


def set_incentive(kv, usd: float, by: str) -> dict:
    """Owner-set value added to the score of a launch proposal. It widens what the rule approves; the reserve and
    the autonomy budget still cap what can actually be spent."""
    v = float(usd)
    if not math.isfinite(v) or not 0 <= v <= MAX_INCENTIVE_USD:
        raise ValueError(f"incentive must be between 0 and {MAX_INCENTIVE_USD:,.0f}")
    s = state(kv)
    s.update(launch_incentive_usd=v, incentive_by=str(by)[:40])
    s["log"].append({"at": _now(), "what": f"launch incentive set to ${v:,.0f} by {str(by)[:40]}", "usd": 0.0})
    return _save(kv, s)


def record_spend(kv, cost_usd: float, what: str) -> dict:
    s = state(kv)
    cost = float(cost_usd)
    s["spent_usd"] += cost
    s["log"].append({"at": _now(), "what": str(what)[:200], "usd": cost})
    return _save(kv, s)


def halt(kv, reason: str) -> dict:
    s = state(kv)
    s["halted"] = str(reason)[:200] or "halted"
    s["at"] = _now()
    return _save(kv, s)


class _Switch(BaseModel):
    enabled: bool
    by: str = "board"


class _Incentive(BaseModel):
    usd: float
    by: str = "board"


class _Budget(BaseModel):
    budget_usd: float
    by: str = "board"


def routes(app, kv, key: str | None = None) -> None:
    key = key if key is not None else os.getenv("ORG_BOARD_KEY", "")

    def board(x_board_key: str) -> None:
        if not key or not hmac.compare_digest(x_board_key, key):
            raise HTTPException(status_code=403, detail="board key required")

    @app.get("/autonomy")
    def get_autonomy() -> dict[str, Any]:
        s = state(kv)
        s.pop("log", None)
        return s

    @app.post("/autonomy")
    def post_autonomy(body: _Switch, x_board_key: str = Header("")) -> dict[str, Any]:
        board(x_board_key)
        s = set_enabled(kv, body.enabled, body.by)
        s.pop("log", None)
        return {"ok": True, **s}

    @app.post("/autonomy/budget")
    def post_budget(body: _Budget, x_board_key: str = Header("")) -> dict[str, Any]:
        board(x_board_key)
        try:
            s = set_budget(kv, body.budget_usd, body.by)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        s.pop("log", None)
        return {"ok": True, **s}

    @app.post("/autonomy/incentive")
    def post_incentive(body: _Incentive, x_board_key: str = Header("")) -> dict[str, Any]:
        board(x_board_key)
        try:
            s = set_incentive(kv, body.usd, body.by)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        s.pop("log", None)
        return {"ok": True, **s}
