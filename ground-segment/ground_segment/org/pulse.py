"""The 5 s pulse: deterministic KPI check of every charter. No LLM, a handful of small queries per call.

pulse(org, facts) owns the lifecycle of the attention items it raises: an item is open while its condition
holds (same key -> raised once) and is marked handled as soon as the condition clears. Key == kind, e.g.
"rfp_open:<id>", so consumers can dispatch on kind.split(":")[0]. Between calls it remembers a few values
(previous DSN cost, best rank, vehicles on the pad, last report tick) in the ledger cache `org_pulse_memory`.
"""

from __future__ import annotations

import copy
from typing import Any

from . import charters
from .world import flight_ok

RESERVE_FLOOR_USD = 1_000_000
READY_FUEL_T = 500
MIN_HEALTH = 0.8
ENDGAME_TICKS = 300        # debt must be gone this close to match end
RANK_DROP = 3
REPORT_EVERY_TICKS = 24
EVENT_HOLD_TICKS = 24      # a one-off event (DSN spend) stays open this long after it was last seen
MEMORY_KEY = "org_pulse_memory"
SEVERITY = {"high": 0, "medium": 1, "low": 2}
# Only items of these kinds are cleared by the pulse; anything else in org_attention belongs to someone else.
KINDS = frozenset({
    "stream_stale", "dsn_spend", "reserve_breach", "repay_debt", "vehicle_idle_on_pad", "vehicle_needs_fuel", "flight_failed",
    "asset_unhealthy", "no_revenue_asset", "no_launch_vehicle", "rfp_open", "no_listings", "no_revenue_line", "rank_drop",
    "goal_overdue", "task_overdue",
})


def _usd(x: Any) -> str:
    return f"${x:,.0f}"


def _ready(facts: dict) -> list[dict]:
    """Fuelled vehicles sitting on Earth."""
    return [a for a in facts.get("assemblies") or []
            if not a.get("off_earth") and not a.get("in_transit") and (a.get("fuel_t") or 0) >= READY_FUEL_T]


def _off_earth(facts: dict) -> list[dict]:
    return [a for a in facts.get("assemblies") or [] if a.get("off_earth")]


def _saturation(market: dict, word: str) -> float | None:
    return next((s.get("saturation") for name, s in market.items() if word in name), None)


def compute_kpis(facts: dict) -> dict[str, dict]:
    """{agent: {kpi_name: value}} for all seven agents, straight from the facts."""
    flights, market, data = facts.get("flights") or {}, facts.get("market") or {}, facts.get("data") or {}
    total, cash = flights.get("total") or 0, facts.get("cash")
    orbit = _off_earth(facts)
    healths = [a["health"] for a in orbit if a.get("health") is not None]
    open_rfps = len((facts.get("rfps") or {}).get("open") or [])
    return {
        "ceo": {"nev": facts.get("nev"), "rank": facts.get("rank"), "ticks_left": facts.get("ticks_left")},
        "vp_launch": {"launch_success_rate": round((total - (flights.get("failed") or 0)) / total, 3) if total else None,
                      "vehicles_ready": len(_ready(facts)), "rud_count": facts.get("rud_count")},
        "vp_orbital": {"assets_in_orbit": len(orbit), "min_health": min(healths) if healths else None,
                       "revenue_per_tick": facts.get("revenue_per_tick")},
        "vp_markets": {"our_listings": len((facts.get("listings") or {}).get("ours") or []), "open_rfps": open_rfps,
                       "contracts_completed": facts.get("contracts_completed"), "utility_revenue": facts.get("utility_revenue")},
        "cfo": {"cash": cash, "debt": facts.get("debt"), "reserve_ok": None if cash is None else cash >= RESERVE_FLOOR_USD},
        "vp_infra": {"data_fresh": bool(data.get("fresh")), "gaps": data.get("gaps"), "dsn_cost": facts.get("dsn_cost")},
        "vp_ventures": {"open_rfps": open_rfps, "compute_saturation": _saturation(market, "compute"),
                        "power_saturation": _saturation(market, "power")},
    }


def _conditions(org, facts: dict, kpis: dict, mem: dict, tick: int) -> dict[str, tuple[str, str, str]]:
    """Every condition that holds right now: {key: (org, severity, summary)}. Updates `mem` in place."""
    active: dict[str, tuple[str, str, str]] = {}

    def add(key: str, owner: str, severity: str, summary: str) -> None:
        active[key] = (owner, severity, summary)

    # VP Infra: stream freshness, paid telemetry spend
    data = facts.get("data") or {}
    if not data.get("fresh"):
        age = data.get("last_packet_age_s")
        add("stream_stale", "vp_infra", "high", "No stream packet yet" if age is None else f"Last stream packet is {age:.0f} s old")
    dsn, prev = facts.get("dsn_cost"), mem.get("dsn_cost")
    if dsn is not None:
        if prev is not None and dsn > prev:
            mem["dsn_spend_tick"], mem["dsn_spend_usd"] = tick, dsn - prev
        mem["dsn_cost"] = dsn
    since = mem.get("dsn_spend_tick")
    if since is not None and 0 <= tick - since < EVENT_HOLD_TICKS:
        add("dsn_spend", "vp_infra", "high", f"DSN downlink spend rose by {_usd(mem.get('dsn_spend_usd') or 0)} at tick {since}")

    # CFO: reserve floor, debt at match end
    cash, debt, left = facts.get("cash"), facts.get("debt") or 0, facts.get("ticks_left")
    if cash is not None and cash < RESERVE_FLOOR_USD:
        add("reserve_breach", "cfo", "high", f"Cash {_usd(cash)} is below the {_usd(RESERVE_FLOOR_USD)} reserve")
    if debt > 0 and left is not None and left < ENDGAME_TICKS:
        add("repay_debt", "cfo", "medium", f"Debt {_usd(debt)} still open with {left} ticks left")

    # VP Launch: idle fuelled vehicle (seen on the pad last pulse too), last flight failed
    ready = [str(a.get("assembly_id")) for a in _ready(facts)]
    idle = [a for a in ready if a in (mem.get("pad_ready") or [])]
    mem["pad_ready"] = ready
    if idle and facts.get("weather") == "clear":
        add("vehicle_idle_on_pad", "vp_launch", "medium", f"Fuelled vehicle {idle[0]} is idle on the pad in clear weather")
    for a in facts.get("assemblies") or []:
        if (not a.get("off_earth") and not a.get("in_transit") and a.get("health") == 1 and not a.get("has_fault")
                and (a.get("fuel_t") is None or a.get("fuel_t") < 1)):
            add("vehicle_needs_fuel", "vp_launch", "medium", f"Vehicle {a.get('assembly_id')} is on the pad with empty tanks")
            break
    flights = facts.get("flights") or {}
    if flights.get("total") and facts.get("assemblies") == []:   # we have flown before and now own nothing at all
        add("no_launch_vehicle", "vp_launch", "medium", "The fleet is empty: nothing can fly or earn until a launch vehicle is built")
    if flights.get("total") and not flight_ok(flights.get("last_outcome")):
        add("flight_failed", "vp_launch", "high", f"Last flight (tick {flights.get('last_tick')}) ended in {flights.get('last_outcome') or 'unknown'}")

    # VP Orbital: unhealthy assets, nothing earning in orbit
    orbit = _off_earth(facts)
    for a in orbit:
        h = a.get("health")
        if a.get("has_fault") or (h is not None and h < MIN_HEALTH):
            add(f"asset_unhealthy:{a.get('assembly_id')}", "vp_orbital", "high",
                f"Asset {a.get('label') or a.get('assembly_id')} health {h}" + (" with a fault" if a.get("has_fault") else ""))
    if not orbit and facts.get("orbit_achieved"):
        add("no_revenue_asset", "vp_orbital", "medium", "Orbit achieved but no asset is off Earth")

    # VP Markets: open RFPs, no listings
    for r in (facts.get("rfps") or {}).get("open") or []:
        add(f"rfp_open:{r.get('id')}", "vp_markets", "high",
            f"RFP {r.get('id')} ({r.get('kind')}) pays {_usd(r.get('payout') or 0)}, bids close at tick {r.get('bid_deadline_tick')}")
    if kpis["vp_markets"]["our_listings"] == 0:
        add("no_listings", "vp_markets", "low", "We have no listing on the exchange")

    # VP Ventures: no recurring revenue
    if not facts.get("revenue_per_tick"):
        add("no_revenue_line", "vp_ventures", "medium", "No recurring revenue per tick yet")

    # CEO: rank fell 3+ places from our best, overdue goals
    rank, best = facts.get("rank"), mem.get("rank_ref")
    if rank is not None:
        if best is None or rank < best:
            best = mem["rank_ref"] = rank
        if rank - best >= RANK_DROP:
            add("rank_drop", "ceo", "medium", f"Rank fell from {best} to {rank}")
    for g in org.goals():
        if g.get("deadline_tick") is not None and tick > g["deadline_tick"]:
            add(f"goal_overdue:{g['goal_id']}", g["owner"], "medium",
                f"Goal '{g['objective']}' ({g['kpi']}) passed its deadline tick {g['deadline_tick']}")

    # Any org: overdue tasks. Follow-up tasks of an overdue-task item are skipped so the chain cannot feed itself.
    for t in org.tasks(status="open"):
        if t.get("due_tick") is not None and tick > t["due_tick"] and "task_overdue" not in t["task_id"] and not t["task_id"].startswith("att:"):
            add(f"task_overdue:{t['task_id']}", t["org"], "low", f"Task '{t['title']}' was due at tick {t['due_tick']}")
    return active


def _write_reports(org, kpis: dict, mem: dict, tick: int) -> None:
    """One report per agent, at most every REPORT_EVERY_TICKS: status and top risk come from its open items."""
    last = mem.setdefault("last_report", {})
    due = [a for a in charters.agents() if last.get(a) is None or not 0 <= tick - last[a] < REPORT_EVERY_TICKS]
    if not due:
        return
    items = org.attention()
    for agent in due:
        mine = sorted((i for i in items if i["org"] == agent), key=lambda i: SEVERITY.get(i["severity"], 3))
        worst = mine[0] if mine else None
        status = {"high": "red", "medium": "amber"}.get(worst["severity"], "green") if worst else "green"
        org.add_report(agent, tick, status, kpis.get(agent, {}), worst["summary"] if worst else "", "")
        last[agent] = tick


def pulse(org, facts: dict) -> list[dict]:
    """Raise / clear attention items and write rate-limited reports. Returns only the items raised by this call."""
    tick = int(facts.get("tick") or 0)
    stored = (org.db.get_cache(MEMORY_KEY) or {}).get("data") or {}
    if stored.get("epoch") != facts.get("epoch"):   # new stream epoch: counters restart, forget the old ones
        stored = {}
    mem = {**copy.deepcopy(stored), "epoch": facts.get("epoch")}

    kpis = compute_kpis(facts)
    active = _conditions(org, facts, kpis, mem, tick)
    open_items = {i["item_id"]: i for i in org.attention()}

    new: list[dict] = []
    for key, (owner, severity, summary) in active.items():
        if key not in open_items and org.raise_attention(key, owner, severity, key, summary, tick):
            new.append({"key": key, "org": owner, "severity": severity, "kind": key, "summary": summary})
    for key, item in open_items.items():
        if key not in active and str(item["kind"]).split(":")[0] in KINDS:
            org.handle_attention(key)

    _write_reports(org, kpis, mem, tick)
    if mem != stored:
        org.db.set_cache(MEMORY_KEY, mem)
    return sorted(new, key=lambda i: SEVERITY[i["severity"]])
