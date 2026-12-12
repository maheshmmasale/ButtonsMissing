"""Strategist: learns from what went wrong in past ticks and writes rules every agent must follow.

Deterministic. It reads the recorded `event` and `flight_playback` packets, groups failures into findings
(what was lost, where, and the warnings that came before), and derives rules. Rules are rows in `org_rules`,
shown on the portal, given to every agent in its review context, and enforced in code: a proposal or a launch
plan that breaks a blocking rule is refused before any money moves.

A person (the board) can waive a rule for a number of ticks; nothing else can.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any

LOSS_WINDOW_TICKS = 800        # how far back a loss counts toward the freeze and node rules
FREEZE_LOSSES = 2              # this many asset losses in the window freezes new launches
SHOTGUN = re.compile(r"\((asm[-_][A-Za-z0-9_-]+)\)")
NODE = re.compile(r"\bat ([a-z0-9_]+)")
CODE = re.compile(r"\[([a-z_]+)\]")
LAUNCH_KINDS = {"launch", "launch_payload", "revenue_asset"}

DDL = """CREATE TABLE IF NOT EXISTS org_rules (rule_id TEXT PRIMARY KEY, title TEXT NOT NULL, text TEXT NOT NULL,
    applies_to TEXT NOT NULL, blocking INTEGER NOT NULL DEFAULT 0, params_json TEXT NOT NULL DEFAULT '{}',
    evidence_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL DEFAULT 'active', waived_until_tick INTEGER,
    waived_by TEXT, updated_tick INTEGER, updated_at TEXT)"""


def init(org) -> None:
    org.db._execute(DDL)


# ---------------------------------------------------------------- findings
def analyze(ledger, tick: int) -> dict[str, Any]:
    """Losses, warnings and flight failures from the recorded stream (all epochs)."""
    losses, warnings, avoided, flights_failed = [], {}, {}, []
    try:
        rows = ledger._fetchall("SELECT tick, payload_json FROM stream_packets WHERE kind='event' ORDER BY tick")
    except Exception:  # noqa: BLE001
        rows = []
    for r in rows:
        try:
            d = json.loads(r["payload_json"])
        except (TypeError, ValueError):
            continue
        cat, msg, sev = str(d.get("category", "")), str(d.get("message", "")), str(d.get("severity", ""))
        t = int(d.get("tick") or r["tick"] or 0)
        asm = (SHOTGUN.search(msg) or [None, ""])[1]
        node = (NODE.search(msg) or [None, ""])[1]
        low = msg.lower()
        if cat == "thermal_runaway" or "shattered" in low or "kessler orbital collision" in low or "avionics fried" in low:
            cause = "thermal_runaway" if cat == "thermal_runaway" else "debris_collision"
            losses.append({"tick": t, "assembly_id": asm, "node": node, "cause": cause, "message": msg[:200]})
        elif cat == "subsystem_fault":
            code = (CODE.search(msg) or [None, "unknown"])[1]
            w = warnings.setdefault(code, {"count": 0, "last_tick": 0, "assemblies": set()})
            w["count"] += 1
            w["last_tick"] = max(w["last_tick"], t)
            if asm:
                w["assemblies"].add(asm)
        elif cat == "impact" and "avoided" in low and node:
            avoided[node] = avoided.get(node, 0) + 1
        elif cat == "impact" and sev in ("warning", "alert") and "strike" in low:
            w = warnings.setdefault("debris_strike", {"count": 0, "last_tick": 0, "assemblies": set()})
            w["count"] += 1
            w["last_tick"] = max(w["last_tick"], t)
    try:
        frows = ledger._fetchall("SELECT tick, payload_json FROM stream_packets WHERE kind='flight_playback' ORDER BY tick")
    except Exception:  # noqa: BLE001
        frows = []
    total = 0
    for r in frows:
        try:
            d = json.loads(r["payload_json"])
        except (TypeError, ValueError):
            continue
        total += 1
        if str(d.get("outcome", "")).lower() not in ("success", "orbit_achieved", "orbit", "orbit_insertion"):
            flights_failed.append({"tick": r["tick"], "assembly_id": d.get("assembly_id"), "phase": d.get("phase"),
                                   "outcome": d.get("outcome"), "diagnostic": str(d.get("diagnostic", ""))[:160]})
    recent = [x for x in losses if tick - x["tick"] <= LOSS_WINDOW_TICKS]
    by_node: dict[str, list] = {}
    for x in recent:
        by_node.setdefault(x["node"] or "unknown", []).append(x)
    return {"tick": tick, "losses": losses, "recent_losses": recent, "losses_by_node": by_node,
            "warnings": {k: {"count": v["count"], "last_tick": v["last_tick"], "assemblies": sorted(v["assemblies"])}
                         for k, v in warnings.items()},
            "avoided_by_node": avoided, "flights_total": total, "flights_failed": flights_failed,
            "summary": summarize(losses, flights_failed, total)}


def summarize(losses: list, failed: list, total: int) -> str:
    causes: dict[str, int] = {}
    for x in losses:
        causes[x["cause"]] = causes.get(x["cause"], 0) + 1
    parts = [f"{total - len(failed)} of {total} flights reached orbit"]
    if losses:
        parts.append(f"{len(losses)} assets lost in orbit (" + ", ".join(f"{n} {c.replace('_', ' ')}" for c, n in sorted(causes.items())) + ")")
    return "; ".join(parts)


# ---------------------------------------------------------------- rules
def derive_rules(f: dict[str, Any]) -> list[dict[str, Any]]:
    rules = []
    recent, tick = f["recent_losses"], f["tick"]
    if len(recent) >= FREEZE_LOSSES:
        rules.append({"rule_id": "freeze_after_losses", "blocking": True, "applies_to": ["vp_launch", "vp_orbital", "vp_ventures", "ceo"],
                      "title": "No new launches or orbital assets until the losses are explained",
                      "text": f"{len(recent)} assets were lost in the last {LOSS_WINDOW_TICKS} ticks. No launch and no new orbital "
                              "asset until a person reviews the root cause and waives this rule.",
                      "params": {"kinds": sorted(LAUNCH_KINDS)},
                      "evidence": {"losses": [{k: x[k] for k in ("tick", "assembly_id", "node", "cause")} for x in recent[-5:]]}})
    for node, xs in f["losses_by_node"].items():
        hits = [x for x in xs if x["cause"] == "debris_collision"]
        if hits and node != "unknown":
            rules.append({"rule_id": f"avoid_node:{node}", "blocking": True, "applies_to": ["vp_launch", "vp_orbital"],
                          "title": f"Do not send assets to {node}",
                          "text": f"{len(hits)} asset(s) were destroyed by debris at {node} in the last {LOSS_WINDOW_TICKS} ticks, and each "
                                  "collision adds more debris there. Choose another shell or wait.",
                          "params": {"node": node}, "evidence": {"losses": [{k: x[k] for k in ("tick", "assembly_id")} for x in hits[-3:]],
                                                                 "conjunctions_avoided": f["avoided_by_node"].get(node, 0)}})
    thermal = [x for x in f["losses"] if x["cause"] == "thermal_runaway"]
    tb = f["warnings"].get("thermal_bus", {})
    if thermal or tb.get("count", 0) >= 3:
        rules.append({"rule_id": "thermal_margin", "blocking": False, "applies_to": ["vp_orbital", "vp_launch", "vp_infra"],
                      "title": "Every orbital design must hold its bus under 335 K",
                      "text": f"{len(thermal)} asset(s) were lost to thermal runaway (above 395 K) and {tb.get('count', 0)} thermal-bus warnings "
                              "were recorded. A design flies only with radiator capacity above its heat load by the T^4 law, and its "
                              "on-orbit program must cut duty above 332 K.",
                      "params": {}, "evidence": {"losses": [{k: x[k] for k in ("tick", "assembly_id", "node")} for x in thermal[-3:]],
                                                 "thermal_bus_warnings": tb.get("count", 0)}})
    if any(x["cause"] == "debris_collision" for x in f["losses"]):
        rules.append({"rule_id": "survival_program_first", "blocking": False, "applies_to": ["vp_orbital", "vp_launch"],
                      "title": "No asset stays in orbit without a working survival program",
                      "text": "Assets destroyed by debris were reported as uncontrolled. Bind a qualified survival program before or "
                              "immediately after arrival, keep power above the attitude-control floor, and deorbit or scrap spent vehicles.",
                      "params": {}, "evidence": {"losses": sum(x["cause"] == "debris_collision" for x in f["losses"])}})
    cu = f["warnings"].get("cryo_ullage", {})
    if cu.get("count", 0) >= 3:
        rules.append({"rule_id": "cryo_management", "blocking": False, "applies_to": ["vp_orbital", "vp_launch"],
                      "title": "Do not park fuelled vehicles in orbit",
                      "text": f"{cu['count']} cryogenic ullage warnings were recorded. Vent or use leftover propellant after insertion, "
                              "or run the cryocooler from the survival program.",
                      "params": {}, "evidence": {"warnings": cu["count"], "last_tick": cu.get("last_tick")}})
    if f["flights_failed"]:
        last = f["flights_failed"][-1]
        if tick - int(last["tick"] or 0) <= LOSS_WINDOW_TICKS:
            rules.append({"rule_id": "ground_after_failed_flight", "blocking": True, "applies_to": ["vp_launch"],
                          "title": "Launches are grounded after a failed flight",
                          "text": f"Flight of {last['assembly_id']} failed at tick {last['tick']} ({last['outcome']}). No launch until "
                                  "the program is requalified and a person waives this rule.",
                          "params": {"kinds": ["launch", "launch_payload"]}, "evidence": {"flight": last}})
    return rules


def sync(org, ledger, tick: int) -> dict[str, Any]:
    """Recompute findings and upsert rules. Rules whose cause has aged out are retired; waivers are kept."""
    init(org)
    f = analyze(ledger, tick)
    rules = derive_rules(f)
    now, live = datetime.now(timezone.utc).isoformat(), set()
    for r in rules:
        live.add(r["rule_id"])
        org.db._execute(
            "INSERT INTO org_rules (rule_id, title, text, applies_to, blocking, params_json, evidence_json, status, updated_tick, updated_at) "
            "VALUES (?,?,?,?,?,?,?,'active',?,?) ON CONFLICT (rule_id) DO UPDATE SET title=excluded.title, text=excluded.text, "
            "applies_to=excluded.applies_to, blocking=excluded.blocking, params_json=excluded.params_json, "
            "evidence_json=excluded.evidence_json, status='active', updated_tick=excluded.updated_tick, updated_at=excluded.updated_at",
            (r["rule_id"], r["title"], r["text"], ",".join(r["applies_to"]), 1 if r["blocking"] else 0,
             json.dumps(r["params"]), json.dumps(r["evidence"]), tick, now))
    for row in org.db._fetchall("SELECT rule_id FROM org_rules WHERE status='active'"):
        if row["rule_id"] not in live:
            org.db._execute("UPDATE org_rules SET status='retired', updated_at=? WHERE rule_id=?", (now, row["rule_id"]))
    return {"summary": f["summary"], "rules": len(rules), "recent_losses": len(f["recent_losses"])}


def rules(org, tick: int, agent: str | None = None) -> list[dict[str, Any]]:
    init(org)
    out = []
    for r in org.db._fetchall("SELECT * FROM org_rules WHERE status='active' ORDER BY blocking DESC, rule_id"):
        applies = r["applies_to"].split(",")
        if agent and agent not in applies:
            continue
        waived = r.get("waived_until_tick") is not None and int(r["waived_until_tick"]) > tick
        out.append({"rule_id": r["rule_id"], "title": r["title"], "text": r["text"], "applies_to": applies,
                    "blocking": bool(r["blocking"]), "params": json.loads(r["params_json"]),
                    "evidence": json.loads(r["evidence_json"]), "waived": waived,
                    "waived_until_tick": r.get("waived_until_tick"), "waived_by": r.get("waived_by")})
    return out


def waive(org, rule_id: str, by: str, tick: int, for_ticks: int = 600) -> bool:
    init(org)
    if not by.strip() or not org.db._fetchone("SELECT 1 AS x FROM org_rules WHERE rule_id=?", (rule_id,)):
        return False
    org.db._execute("UPDATE org_rules SET waived_until_tick=?, waived_by=? WHERE rule_id=?", (tick + for_ticks, by[:60], rule_id))
    return True


def violations(org, tick: int, kind: str, destination: str | None = None) -> list[str]:
    """Blocking rules a proposal or launch plan of this kind (and destination) would break."""
    out = []
    for r in rules(org, tick):
        if not r["blocking"] or r["waived"]:
            continue
        p = r["params"]
        if "kinds" in p and kind in p["kinds"]:
            out.append(f"{r['rule_id']}: {r['title']}")
        elif "node" in p and destination and p["node"] == destination and kind in LAUNCH_KINDS:
            out.append(f"{r['rule_id']}: {r['title']}")
    return out


def for_context(org, tick: int, agent: str) -> list[str]:
    """Short rule lines for an agent's review context."""
    return [("[BLOCKING] " if r["blocking"] and not r["waived"] else "") + r["title"] + ". " + r["text"][:220]
            for r in rules(org, tick, agent)]


def routes(app, org, tick_fn, key: str | None = None) -> None:
    import hmac
    import os

    from fastapi import Header, HTTPException

    key = key if key is not None else os.getenv("ORG_BOARD_KEY", "")

    @app.post("/rules/{rule_id}/waive")
    def waive_rule(rule_id: str, x_board_key: str = Header(""), x_approver: str = Header("")) -> dict[str, Any]:
        if not key or not hmac.compare_digest(x_board_key, key):
            raise HTTPException(status_code=403, detail="board key required")
        if not waive(org, rule_id, x_approver, int(tick_fn() or 0)):
            raise HTTPException(status_code=400, detail="unknown rule or missing X-Approver")
        return {"ok": True, "rule_id": rule_id}
