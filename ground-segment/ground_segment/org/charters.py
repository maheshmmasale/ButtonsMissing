"""Charter loader and the access / approval rules derived from it (README: company org)."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

PATH = Path(__file__).with_name("charters.json")


@lru_cache(maxsize=1)
def load() -> dict:
    return json.loads(PATH.read_text())


def agents() -> list[str]:
    return list(load()["agents"])


def charter(agent: str) -> dict:
    return load()["agents"][agent]


def boss(agent: str) -> str | None:
    return charter(agent).get("reports_to")


def reports(agent: str) -> list[str]:
    return [a for a, c in load()["agents"].items() if c.get("reports_to") == agent]


def can_read(agent: str, resource: str) -> bool:
    """`resource` like 'flight_traces' or 'org_reports:vp_launch'. Scopes: ':all', ':own', bare name."""
    name, _, scope = resource.partition(":")
    for grant in charter(agent).get("reads", []):
        g_name, _, g_scope = grant.partition(":")
        if g_name != name:
            continue
        if not g_scope or g_scope in ("all", "read") or not scope:
            return True
        if g_scope == "own" and scope in ("own", agent):
            return True
        if g_scope == scope:
            return True
    return False


def serves(provider: str, interface: str) -> dict | None:
    return (charter(provider).get("serves") or {}).get(interface)


def approvers(proposer: str, cost_usd: float, new_business: bool = False, affected: tuple = ()) -> list[str]:
    """Approval tier from the charters: owner VP / VP + CFO / Investment Committee."""
    c = load()
    owner = proposer if proposer in c["agents"] else "ceo"
    if new_business:
        tier = c["approval_tiers"][-1]
    else:
        tier = next(t for t in c["approval_tiers"] if t["max_usd"] is None or cost_usd <= t["max_usd"])
    out: list[str] = []
    for a in tier["approvers"]:
        if a == "owner_vp":
            out.append(owner)
        elif a == "investment_committee":
            out += ["ceo", "cfo", owner, *affected]
        else:
            out.append(a)
    return list(dict.fromkeys(x for x in out if x in c["agents"]))
