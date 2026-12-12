"""SINGLE-WRITER GATE + DISPATCHER. The only code path allowed to call POST /v1/company/actions.

proposal = {"proposal_id", "agent", "mission_id"?, "rationale", "cost_estimate_usd"?, "risk"?, "actions": [...],
            "target_tick"?, "step"?}
Pipeline: mode -> schema (deny unknown fields) -> caps -> safety -> budget -> idempotency -> dispatch -> intents ledger.
Outcome is confirmed later from action_receipt rows (see confirm()).
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import store
from .client import SpaceRaceClient
from .config import Settings, settings as load_settings

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "spacerace-docs" / "schema.json"
CASH_RESERVE_FLOOR_USD = 250_000.0
HUMAN_APPROVAL_USD = 300_000.0


def load_action_schema(path: Path = SCHEMA_PATH) -> dict[str, dict]:
    data = json.loads(path.read_text())
    return {a["kind"]: a for a in data["actions"]}


@dataclass
class Verdict:
    status: str                      # approved | rejected | needs_human
    reasons: list[str] = field(default_factory=list)
    idempotency_key: str = ""

    def as_dict(self) -> dict:
        return {"status": self.status, "reasons": self.reasons, "idempotency_key": self.idempotency_key}


class Gate:
    def __init__(self, conn: sqlite3.Connection, client: SpaceRaceClient | None = None, cfg: Settings | None = None,
                 action_schema: dict | None = None, world: dict | None = None):
        self.conn, self.cfg = conn, cfg or load_settings()
        self.client = client
        self.schema = action_schema or load_action_schema()
        self.world = world or {}     # {"spaceport": {...}, "cash_usd": float, "qualified_programs": set(sha)}

    # ---------- validators ----------
    def check_schema(self, actions: list[dict]) -> list[str]:
        errs = []
        if not 1 <= len(actions) <= 64:
            errs.append("batch must have 1..64 actions")
        for i, a in enumerate(actions):
            spec = self.schema.get(a.get("kind", ""))
            if spec is None:
                if a.get("kind") in ("hitl_flight", "hitl_autonomy"):
                    continue
                errs.append(f"[{i}] unknown action kind {a.get('kind')!r}")
                continue
            allowed = set(spec["fields"]) | {"kind"}
            unknown = set(a) - allowed
            if unknown:
                errs.append(f"[{i}] {a['kind']}: unknown fields {sorted(unknown)} (deny_unknown_fields)")
            missing = [r for r in spec.get("required", []) if r not in a]
            if missing:
                errs.append(f"[{i}] {a['kind']}: missing required {missing}")
        return errs

    def check_caps(self, actions: list[dict]) -> list[str]:
        errs = []
        launches = sum(1 for a in actions if a.get("kind") == "launch_transit" and "launch_azimuth_deg" in a)
        if launches > 4:
            errs.append("max 4 surface launches per tick")
        for a in actions:
            if a.get("kind") == "spot_trade" and abs(float(a.get("delta_tonnes", 0))) > 500:
                errs.append("spot_trade |delta_tonnes| must be <= 500")
        return errs

    def check_safety(self, actions: list[dict]) -> tuple[list[str], list[str]]:
        errs, human = [], []
        sp = self.world.get("spaceport") or {}
        for a in actions:
            if a.get("kind") != "launch_transit":
                continue
            if a.get("weather_override"):
                human.append("weather_override=true needs human approval (1.65x shear + lightning RUD risk)")
            if "launch_azimuth_deg" in a and sp:
                az = float(a["launch_azimuth_deg"])
                if not sp["min_azimuth_deg"] <= az <= sp["max_azimuth_deg"]:
                    errs.append(f"azimuth {az} outside corridor [{sp['min_azimuth_deg']}, {sp['max_azimuth_deg']}]")
                wx = (sp.get("weather") or {}).get("clearance")
                if wx and wx != "clear":
                    errs.append(f"home weather is {wx}; hold for clear")
            if "launch_azimuth_deg" not in a and "tof_hours" not in a:
                errs.append("launch_transit needs launch_azimuth_deg (Earth) or tof_hours (orbital)")
            if "tof_hours" in a and not 1.0 <= float(a["tof_hours"]) <= 200_000.0:
                errs.append("tof_hours must be in 1..200000")
        for a in actions:
            if a.get("kind") == "bind_flight_software" and self.world.get("require_qualified", True):
                q = self.world.get("qualified_programs", set())
                if a.get("program_id") not in q:
                    human.append(f"program {a.get('program_id')} not in qualified registry")
        return errs, human

    def check_budget(self, proposal: dict) -> tuple[list[str], list[str]]:
        errs, human = [], []
        cost = float(proposal.get("cost_estimate_usd", 0) or 0)
        cash = self.world.get("cash_usd")
        if cash is not None and cost and cash - cost < CASH_RESERVE_FLOOR_USD:
            errs.append(f"would breach cash reserve floor ${CASH_RESERVE_FLOOR_USD:,.0f}")
        if cost >= HUMAN_APPROVAL_USD:
            human.append(f"cost ${cost:,.0f} >= ${HUMAN_APPROVAL_USD:,.0f}")
        if any(a.get("kind") == "draw_credit" for a in proposal["actions"]):
            human.append("draw_credit needs human approval")
        return errs, human

    # ---------- main entry ----------
    def idempotency_key(self, proposal: dict) -> str:
        if proposal.get("idempotency_key"):
            return proposal["idempotency_key"]
        base = proposal.get("mission_id") or proposal["proposal_id"]
        return f"{self.cfg.idem_prefix}:{base}:{proposal.get('step', '0')}:t{proposal.get('target_tick', 'na')}"

    def evaluate(self, proposal: dict, approved_by_human: bool = False) -> Verdict:
        proposal.setdefault("proposal_id", f"prp-{uuid.uuid4().hex[:8]}")
        actions = proposal["actions"]
        reasons = self.check_schema(actions) + self.check_caps(actions)
        s_err, s_h = self.check_safety(actions)
        b_err, b_h = self.check_budget(proposal)
        reasons += s_err + b_err
        key = self.idempotency_key(proposal)
        if reasons:
            return Verdict("rejected", reasons, key)
        human = s_h + b_h
        if human and not approved_by_human:
            return Verdict("needs_human", human, key)
        return Verdict("approved", [], key)

    def submit(self, proposal: dict, approved_by_human: bool = False) -> dict:
        v = self.evaluate(proposal, approved_by_human)
        mode = self.cfg.gate_mode
        row = {"proposal_id": proposal["proposal_id"], "verdict": v.as_dict(), "mode": mode}
        status, http_status, body = v.status, None, None
        if v.status == "approved":
            if mode == "live":
                if self.client is None:
                    raise RuntimeError("live mode requires a client")
                http_status, body = self.client.post_actions(v.idempotency_key, proposal["actions"])
                status = ("deduped" if body.get("deduplicated") else "queued") if http_status == 200 else "http_error"
            else:
                status = f"approved_{mode}"
        self.conn.execute(
            "INSERT INTO intents (proposal_id, idempotency_key, actions_json, mode, verdict_json, http_status, http_body_json, status) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(idempotency_key) DO UPDATE SET http_status=excluded.http_status, "
            "http_body_json=excluded.http_body_json, status=excluded.status, verdict_json=excluded.verdict_json, mode=excluded.mode",
            (proposal["proposal_id"], v.idempotency_key, json.dumps(proposal["actions"]), mode, json.dumps(v.as_dict()),
             http_status, json.dumps(body) if body is not None else None, status))
        row.update(status=status, http_status=http_status, body=body)
        return row


def receipts_since(conn: sqlite3.Connection, tick: int) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT tick, ok, summary, created_id FROM receipts WHERE tick >= ? ORDER BY seq", (tick,))]


def world_from_whoami(w: dict, conn: sqlite3.Connection | None = None) -> dict:
    sp = dict(w.get("home_spaceport") or {})
    sp.setdefault("lat_deg", sp.get("lat"))
    q = set()
    if conn is not None:
        q = {r[0] for r in conn.execute("SELECT json_extract(params_json,'$.program_name') FROM qualification_runs WHERE pass=1 AND kind='hitl_flight'")}
    return {"spaceport": sp, "cash_usd": w.get("cash_usd"), "qualified_programs": q, "tick": w.get("tick")}


def open_gate(db_path: str | None = None) -> Gate:
    cfg = load_settings()
    conn = store.connect(db_path or cfg.db_path)
    client = SpaceRaceClient(cfg, source="daemon")
    return Gate(conn, client, cfg, world=world_from_whoami(client.whoami(), conn))
