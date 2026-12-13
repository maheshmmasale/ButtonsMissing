"""The CFO's single decision rule (delta NEV) and the approval flow.

SHADOW ONLY: nothing here sends anything to the game. A proposal's "actions" are stored as drafts on the decision row.
"""

from __future__ import annotations

import math
import uuid

from . import charters, messages

RESERVE_FLOOR_USD = 1_000_000
SOURCED_INPUTS = ("p_success", "value_success", "value_loss", "cost_usd")


def _num(name: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be a finite non-negative number, got {value!r}")
    return float(value)


def delta_nev(p_success, value_success, value_loss, cost_usd, earnings_per_tick=0.0, ticks_left=0, ticks_to_revenue=0) -> dict:
    """dNEV = p*value_success - (1-p)*value_loss - cost + p*earnings_per_tick*max(0, ticks_left - ticks_to_revenue)."""
    p, win, loss, cost, rate, left, wait = (_num(n, v) for n, v in (
        ("p_success", p_success), ("value_success", value_success), ("value_loss", value_loss), ("cost_usd", cost_usd),
        ("earnings_per_tick", earnings_per_tick), ("ticks_left", ticks_left), ("ticks_to_revenue", ticks_to_revenue)))
    if p > 1:
        raise ValueError(f"p_success must be between 0 and 1, got {p_success!r}")
    earnings = p * rate * max(0.0, left - wait)
    return {"p_success": p, "value_success": round(win, 2), "value_loss": round(loss, 2), "cost_usd": round(cost, 2),
            "expected_earnings": round(earnings, 2), "delta_nev": round(p * win - (1 - p) * loss - cost + earnings, 2)}


def score_proposal(proposal: dict, cash: float | None, ticks_left: int) -> dict:
    """The dNEV memo: breakdown plus verdict (approve / reject / veto_reserve / needs_evidence)."""
    memo = delta_nev(proposal.get("p_success"), proposal.get("value_success"), proposal.get("value_loss"),
                     proposal.get("cost_usd"), proposal.get("earnings_per_tick") or 0.0, ticks_left,
                     proposal.get("ticks_to_revenue") or 0)
    incentive = proposal.get("incentive_usd") or 0.0
    if incentive:   # owner-set strategic value (for example for launches): shown separately, never mixed into the measured terms
        inc = _num("incentive_usd", incentive)
        memo = {**memo, "base_delta_nev": memo["delta_nev"], "incentive_usd": round(inc, 2), "delta_nev": round(memo["delta_nev"] + inc, 2)}
    sources = dict(proposal.get("sources") or {})
    missing = [k for k in SOURCED_INPUTS if not sources.get(k)]
    reserve_after = None if cash is None else round(cash - memo["cost_usd"], 2)
    if missing:
        verdict = "needs_evidence"
    elif memo["delta_nev"] <= 0:
        verdict = "reject"
    elif reserve_after is not None and reserve_after < RESERVE_FLOOR_USD:
        verdict = "veto_reserve"
    else:
        verdict = "approve"
    return {**memo, "verdict": verdict, "reserve_after": reserve_after, "ticks_left": ticks_left,
            "sources": sources, "missing_sources": missing}


def decide(org, proposal: dict, memo: dict, votes: dict | None, tick: int) -> dict:
    """Run the approval tier for a scored proposal, record the decision and tell the approvers. Never acts on the game."""
    proposer, cost = proposal["proposer"], _num("cost_usd", proposal.get("cost_usd"))
    if "cost_usd" in memo and abs(_num("memo cost_usd", memo["cost_usd"]) - cost) > 0.01:
        raise ValueError("memo was scored for a different cost_usd than the proposal")
    approvers = charters.approvers(proposer, cost, bool(proposal.get("new_business")), tuple(proposal.get("affected") or ()))
    ok = memo.get("verdict") == "approve"
    default, given = ("yes" if ok else "no"), dict(votes or {})
    override = given.get("ceo") == "override"
    cast = {}
    for a in approvers:
        vote = default if a == "cfo" else "yes" if (a == "ceo" and override) else given.get(a, default)
        if vote not in ("yes", "no"):
            raise ValueError(f"vote from {a} must be 'yes' or 'no', got {vote!r}")
        cast[a] = vote
    if "cfo" in approvers and not ok:  # CFO veto stands unless the CEO overrides; the override is logged
        status = "approved_override" if override else "vetoed"
        if override:
            memo, cast["ceo"] = {**memo, "ceo_override": True}, "override"
    elif not ok or "no" in cast.values():
        status = "rejected"
    else:
        status = "approved"

    did = proposal.get("id") or f"dec-{uuid.uuid4().hex[:10]}"
    title = str(proposal.get("title", ""))[:160]
    sender = proposer if proposer in charters.agents() else "cfo"
    body = {"title": title, "delta_nev": memo.get("delta_nev"), "cost_usd": cost, "verdict": memo.get("verdict"),
            "approvers": approvers, "decision_id": did}
    recipients = [a for a in approvers if a != sender]
    for a in recipients:  # check every memo before anything is stored
        messages.validate("decision_memo", sender, a, body)
    org.record_decision(proposer, title, proposal.get("kind", ""), cost, memo.get("delta_nev"), memo, approvers, cast, status,
                        list(proposal.get("actions") or []), tick, decision_id=did)
    for a in recipients:
        messages.send(org, "decision_memo", sender, a, tick, body, refs=[f"org_decisions:{did}"])
    return {"decision_id": did, "status": status, "approvers": approvers, "votes": cast, "memo": memo}
