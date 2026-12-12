"""Bridge from an APPROVED org decision to a ground-segment mission (POST /missions).

The org never writes to the game. It only hands a validated mission spec to the ground segment's single-writer
gate. Conservative defaults: mode "shadow" sends nothing; "approve" needs a board approval per decision; "auto"
sends only cheap, non-launch, non-destructive decisions and queues everything else for the board.
A send is never retried automatically; a "sent" or "failed" execution is not sent again by step().
"""

from __future__ import annotations

import asyncio
import os
import re
from datetime import datetime, timezone
from typing import Any

from .. import missions
from ..log import log_event
from ..orbit_mission import MissionRefused, assert_fdir_before_launch, check_action_fields

MODES = ("shadow", "approve", "auto")
APPROVED_STATUSES = ("approved", "approved_override")
BOARD_ONLY_KINDS = frozenset({"draw_credit", "scrap_assembly"})
RECEIPT_KEYS = ("blueprint_id", "kit_id", "assembly_id", "name", "node_id")   # first present names the step in its receipt
MAX_DETAIL = 300

DDL = """CREATE TABLE IF NOT EXISTS org_executions (execution_id TEXT PRIMARY KEY, decision_id TEXT NOT NULL,
    mode TEXT NOT NULL, status TEXT NOT NULL, http_status INTEGER, detail TEXT, tick INTEGER, created_at TEXT, updated_at TEXT)"""


def mode_from_env() -> str:
    mode = os.getenv("ORG_EXECUTE_MODE", "shadow").strip().lower()
    return mode if mode in MODES else "shadow"   # an unknown value must never enable sending


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")


def mission_id(decision_id: str) -> str:
    return ("org-" + slug(decision_id))[:48].rstrip("-")


def _has_placeholder(value: Any) -> bool:
    if isinstance(value, str):
        return value.lstrip().startswith("<")
    if isinstance(value, dict):
        return any(_has_placeholder(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_placeholder(v) for v in value)
    return False


def _build(decision: dict) -> tuple[dict | None, str]:
    actions = decision.get("actions")
    if not isinstance(actions, list) or not actions:
        return None, "no actions"
    did = decision.get("decision_id")
    if not did or not slug(did):
        return None, "no usable decision_id"
    steps = []
    for i, a in enumerate(actions):
        if not isinstance(a, dict):
            return None, f"action {i} is not an object"
        if _has_placeholder(a):
            return None, f"action {i} contains a placeholder"
        problems = check_action_fields(a)
        if problems:
            return None, "; ".join(problems)
        step: dict[str, Any] = {"name": f"{i}-{slug(a['kind']).replace('-', '_')}", "actions": [a]}
        ref = next((str(a[k]) for k in RECEIPT_KEYS if a.get(k)), None)
        if ref:
            step["receipt"] = {"contains": [ref]}
        steps.append(step)
    spec = {"steps": steps}
    problems = missions.validate_spec(spec)
    if problems:
        return None, "; ".join(problems)
    try:
        assert_fdir_before_launch(spec)
    except MissionRefused as exc:
        return None, str(exc)
    return {"mission_id": mission_id(did), "spec": spec}, ""


def to_mission(decision: dict) -> dict | None:
    return _build(decision)[0]


def why_not(decision: dict) -> str:
    """Empty string when the decision converts; otherwise the reason it does not."""
    return _build(decision)[1]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def record(org, execution_id: str, decision_id: str, mode: str, status: str, detail: str = "",
           http_status: int | None = None, tick: int | None = None) -> None:
    now = _now()
    org.db._execute(DDL)
    org.db._execute(
        "INSERT INTO org_executions (execution_id, decision_id, mode, status, http_status, detail, tick, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT (execution_id) DO UPDATE SET mode=excluded.mode, status=excluded.status, "
        "http_status=excluded.http_status, detail=excluded.detail, tick=excluded.tick, updated_at=excluded.updated_at",
        (execution_id, decision_id, mode, status, http_status, str(detail)[:MAX_DETAIL], tick, now, now))


def get(org, execution_id: str) -> dict | None:
    org.db._execute(DDL)
    return org.db._fetchone("SELECT * FROM org_executions WHERE execution_id=?", (execution_id,))


def executions(org, limit: int = 20) -> list[dict]:
    org.db._execute(DDL)
    return org.db._fetchall("SELECT * FROM org_executions ORDER BY updated_at DESC, execution_id LIMIT ?", (limit,))


class Executor:
    def __init__(self, org, mode: str, base_url: str, internal_key: str, http=None,
                 auto_max_usd: float = 25000.0, auto_launch: bool = False) -> None:
        self.org = org
        self.mode = mode if mode in MODES else "shadow"
        self.base_url = (base_url or "").rstrip("/")
        self.internal_key = internal_key or ""
        self.http = http
        self.auto_max_usd = float(auto_max_usd)
        self.auto_launch = bool(auto_launch)
        self._lock = asyncio.Lock()
        self.tick = 0
        org.db._execute(DDL)

    @classmethod
    def from_env(cls, org, http=None) -> "Executor":
        try:
            cap = float(os.getenv("ORG_AUTO_MAX_USD", "25000"))
        except ValueError:
            cap = 25000.0
        return cls(org, mode_from_env(), os.getenv("GROUND_SEGMENT_URL", ""), os.getenv("GROUND_SEGMENT_KEY", ""),
                   http=http, auto_max_usd=cap, auto_launch=os.getenv("ORG_AUTO_LAUNCH", "") == "on")

    # ---- policy ----
    def eligible(self, decision: dict) -> tuple[bool, str]:
        if decision.get("status") not in APPROVED_STATUSES:
            return False, f"status {decision.get('status')!r} is not approved"
        memo = decision.get("memo") or {}
        if memo.get("verdict") != "approve" and memo.get("ceo_override") is not True:
            return False, "memo verdict is not approve"
        mid = mission_id(decision.get("decision_id") or "")
        row = get(self.org, mid)
        if row and row["status"] == "sent":
            return False, "already sent"
        mission, reason = _build(decision)
        if mission is None:
            return False, reason
        return True, ""

    def auto_ok(self, decision: dict) -> bool:
        kinds = {a.get("kind") for a in decision.get("actions") or []}
        if kinds & BOARD_ONLY_KINDS:
            return False
        if "launch_transit" in kinds and not self.auto_launch:
            return False
        try:
            return float(decision.get("cost_usd")) <= self.auto_max_usd
        except (TypeError, ValueError):
            return False   # unknown cost is never auto

    # ---- loop ----
    async def step(self, tick: int) -> list[dict]:
        self.tick = int(tick or 0)
        out: list[dict] = []
        decisions = [d for s in APPROVED_STATUSES for d in self.org.decisions(limit=200, status=s)]
        for d in decisions:
            mid = mission_id(d.get("decision_id") or "")
            row = get(self.org, mid)
            if row and not (row["status"] == "shadowed" and self.mode != "shadow"):
                continue   # sent / failed / refused / blocked / awaiting_board / already shadowed: nothing to do
            if d.get("kind") == "launch_payload":
                continue   # payload launches are run (and queued) by the launch driver, with its own safety checks
            ok, reason = self.eligible(d)
            if not ok:   # approved, but there is no safe automatic path yet: say so in the queue instead of staying silent
                if not row and reason not in ("memo verdict is not approve", "already sent") and not reason.startswith("status"):
                    record(self.org, mid, d["decision_id"], self.mode, "not_executable", f"approved; needs a person: {reason}", None, tick)
                    out.append({"execution_id": mid, "status": "not_executable"})
                continue
            n = len(d["actions"])
            if self.mode == "shadow":
                record(self.org, mid, d["decision_id"], "shadow", "shadowed", f"would send {n} actions", None, tick)
                out.append({"execution_id": mid, "status": "shadowed"})
            elif self.mode == "approve" or not self.auto_ok(d):
                record(self.org, mid, d["decision_id"], self.mode, "awaiting_board", f"{n} actions await board approval",
                       None, tick)
                out.append({"execution_id": mid, "status": "awaiting_board"})
            else:
                out.append(await self.send(d, "auto"))
        return out

    async def send(self, decision: dict, actor: str) -> dict:
        mission, reason = _build(decision)
        did = decision.get("decision_id", "")
        mid = mission_id(did)
        if mission is None:
            record(self.org, mid, did, self.mode, "refused", reason, None, self.tick)
            return {"execution_id": mid, "status": "refused", "detail": reason}
        if not self.base_url or not self.internal_key:
            record(self.org, mid, did, self.mode, "blocked", "no ground segment configured", None, self.tick)
            return {"execution_id": mid, "status": "blocked", "detail": "no ground segment configured"}
        async with self._lock:
            row = get(self.org, mid)
            if row and row["status"] == "sent":
                return {"execution_id": mid, "status": "sent", "detail": row.get("detail") or ""}
            # Pessimistic marker: if the process dies mid-request this row stays "failed" and is never auto-resent.
            record(self.org, mid, did, self.mode, "failed", f"send in progress by {actor}", None, self.tick)
            status, code, detail = "failed", None, ""
            try:
                resp = await self._post(mission)
                code = int(resp.status_code)
                detail = self._detail(resp)
                if code in (200, 201):
                    status = "sent"
                    detail = f"sent by {actor}: {detail}" if detail else f"sent by {actor}"
                elif code in (409, 422):
                    status = "refused"
                else:
                    status = "failed"
            except Exception as exc:  # noqa: BLE001 - transport errors are recorded, never retried here
                detail = f"{type(exc).__name__}: {str(exc)[:200]}"
            record(self.org, mid, did, self.mode, status, detail, code, self.tick)
            log_event("org", "execution", execution_id=mid, status=status, http_status=code, actor=actor)
            return {"execution_id": mid, "status": status, "http_status": code, "detail": str(detail)[:MAX_DETAIL]}

    async def _post(self, mission: dict):
        url = f"{self.base_url}/missions"
        headers = {"X-Internal-Key": self.internal_key}
        if self.http is not None:
            return await self.http.post(url, json=mission, headers=headers)
        import httpx

        async with httpx.AsyncClient(timeout=15.0) as client:
            return await client.post(url, json=mission, headers=headers)

    @staticmethod
    def _detail(resp) -> str:
        try:
            body = resp.json()
            text = body.get("detail", body) if isinstance(body, dict) else body
        except Exception:  # noqa: BLE001
            text = getattr(resp, "text", "")
        return str(text)[:MAX_DETAIL]

    async def approve(self, decision_id: str, actor: str) -> dict:
        mid = mission_id(decision_id)
        row = get(self.org, mid)
        if not row or row["status"] not in ("awaiting_board", "failed"):
            return {"execution_id": mid, "status": row["status"] if row else "unknown",
                    "detail": "not awaiting approval", "ok": False}
        decision = next((d for d in self.org.decisions(limit=1000) if d.get("decision_id") == decision_id), None)
        if decision is None:
            return {"execution_id": mid, "status": row["status"], "detail": "decision not found", "ok": False}
        ok, reason = self.eligible(decision)
        if not ok:
            return {"execution_id": mid, "status": row["status"], "detail": reason, "ok": False}
        res = await self.send(decision, actor)
        res["ok"] = res.get("status") == "sent"
        return res
