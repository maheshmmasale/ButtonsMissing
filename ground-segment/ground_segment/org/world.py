"""World facts for the org loop: one flat snapshot of the ledger, plus each agent's need-to-know view of it.

build_facts(ledger) reads the GroundStore (telemetry cache, stream packets, market snapshots) and never raises:
a source that is missing or malformed leaves its keys at None / empty. view(agent, facts) projects the facts
through the agent's charter `reads` grants (charters.can_read), so a VP only sees what its charter allows.
"""

from __future__ import annotations

import json
import statistics
from datetime import datetime, timezone
from typing import Any, Callable

from . import charters

MATCH_END_TICK = 10080
OUR_COMPANY_ID = "co-36923"
FRESH_SECONDS = 30.0
# Same set the rest of the ground segment treats as a good flight (status.ORBIT_SUCCESS_OUTCOMES).
GOOD_OUTCOMES = frozenset({"success", "orbit_achieved", "orbit", "orbit_insertion"})
COMPANY_KEYS = ("tick", "ticks_left", "nev", "rank", "teams", "orbit_achieved")
ASSEMBLY_KEYS = ("assembly_id", "label", "node_id", "in_transit", "health", "fuel_t", "has_fault")
SCORE_KEYS = {  # facts key -> leaderboard score key
    "nev": "net_economic_value", "orbit_achieved": "earth_orbit_achieved", "rud_count": "rud_count",
    "contracts_completed": "contracts_completed", "dsn_cost": "dsn_downlink_cost", "utility_revenue": "utility_revenue",
    "fleet_value": "fleet_value", "infrastructure_value": "infrastructure_value",
}


def flight_ok(outcome: Any) -> bool:
    return str(outcome or "").strip().lower() in GOOD_OUTCOMES


def health_band(assembly: dict) -> str:
    """ok / degraded / critical. A fault or unknown health is never better than degraded."""
    h = _num(assembly.get("health"))
    if h is not None and h < 0.4:
        return "critical"
    return "degraded" if h is None or h < 0.8 or assembly.get("has_fault") else "ok"


def _num(x: Any) -> float | None:
    try:
        return None if x is None or isinstance(x, bool) else float(x)
    except (TypeError, ValueError):
        return None


def _safe(fn: Callable[[], Any], default: Any) -> Any:
    try:
        out = fn()
        return default if out is None else out
    except Exception:  # noqa: BLE001  facts must never take the 5 s pulse down
        return default


def _latest(ledger, source: str) -> dict:
    rows = ledger.market_history(source, limit=1)
    return (rows[0].get("payload") or {}) if rows else {}


def _age_seconds(iso: str | None) -> float | None:
    if not iso:
        return None
    then = datetime.fromisoformat(iso)
    if then.tzinfo is None:
        then = then.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - then).total_seconds())


def _revenue_per_tick(ledger, epoch: int) -> float | None:
    """Change of the beamed + compute revenue counters between the two newest telemetry pulses, per tick."""
    rows = ledger._fetchall(
        "SELECT tick, payload_json FROM stream_packets WHERE kind='telemetry_pulse' AND stream_epoch=? "
        "ORDER BY tick DESC, seq DESC LIMIT 2", (epoch,))
    if len(rows) < 2:
        return None
    new, old = ({"tick": r["tick"], **json.loads(r["payload_json"])} for r in rows)
    dt = int(new["tick"]) - int(old["tick"])
    total = lambda p: (_num(p.get("beamed_power_revenue_usd")) or 0.0) + (_num(p.get("orbital_compute_revenue_usd")) or 0.0)  # noqa: E731
    delta = total(new) - total(old)
    return round(delta / dt, 4) if dt > 0 and delta >= 0 else None


def _flights(ledger) -> dict:
    rows = ledger._fetchall(
        "SELECT tick, payload_json FROM stream_packets WHERE kind='flight_playback' ORDER BY stream_epoch, seq")
    out = {"total": len(rows), "failed": 0, "last_outcome": None, "last_tick": None}
    for r in rows:
        p = json.loads(r["payload_json"])
        out["failed"] += 0 if flight_ok(p.get("outcome")) else 1
        out["last_outcome"], out["last_tick"] = p.get("outcome"), p.get("tick", r["tick"])
    return out


def _assemblies(pulse: dict) -> list[dict]:
    out = []
    for a in pulse.get("assemblies") or []:
        node = str(a.get("node_id") or "")
        out.append({**{k: a.get(k) for k in ASSEMBLY_KEYS}, "off_earth": bool(node) and not node.startswith("earth")})
    return out


def _market(ledger) -> dict:
    sectors = (_latest(ledger, "macro").get("macro_economy") or {}).get("sectors") or {}
    return {name: {"price": _num(s.get("clearing_price_usd")), "saturation": _num(s.get("saturation_ratio"))}
            for name, s in sectors.items()}


def _listings(ledger, company_id: str) -> dict:
    rows = _latest(ledger, "listings").get("listings") or []
    software = [p for r in rows if str(r.get("service_kind") or "").startswith("software")
                if (p := _num(r.get("unit_price"))) is not None]
    return {"total": len(rows),
            "ours": [{"id": r.get("id"), "kind": r.get("service_kind"), "price": r.get("unit_price")}
                     for r in rows if r.get("company_id") == company_id],
            "software_median": statistics.median(software) if software else None}


def _rfps(ledger, tick: int | None) -> dict:
    rows = _latest(ledger, "rfps").get("rfps") or []
    is_open = lambda r: (tick is not None and r.get("bid_deadline_tick") is not None  # noqa: E731
                         and int(r.get("release_tick") or 0) <= tick < int(r["bid_deadline_tick"]))
    return {"total": len(rows),
            "open": [{k: r.get(k) for k in ("id", "payout", "kind", "bid_deadline_tick")} for r in rows if is_open(r)]}


def _data(ledger, epoch: int, gaps: Any) -> dict:
    def newest() -> str | None:
        row = ledger._fetchone("SELECT received_at FROM stream_packets WHERE stream_epoch=? ORDER BY seq DESC LIMIT 1", (epoch,))
        return row["received_at"] if row else (ledger.get_cache("latest_telemetry") or {}).get("updated_at")
    age = _safe(lambda: _age_seconds(newest()), None)
    return {"last_packet_age_s": None if age is None else round(age, 1), "fresh": age is not None and age < FRESH_SECONDS,
            "gaps": gaps}


def build_facts(ledger) -> dict:
    """Snapshot of everything the org loop reasons about. Never raises; unknown values are None / empty."""
    cursor = _safe(lambda: ledger.get_cursor(), {})
    epoch = int(_num(cursor.get("stream_epoch")) or 0)
    company_id = cursor.get("company_id") or OUR_COMPANY_ID
    pulse = _safe(lambda: (ledger.get_cache("latest_telemetry") or {}).get("data"), {})
    if not isinstance(pulse, dict):
        pulse = {}
    ticks = [int(t) for t in (_num(pulse.get("tick")), _num(cursor.get("last_tick")) or None) if t is not None]
    tick = max(ticks) if ticks else None

    board = _safe(lambda: _latest(ledger, "leaderboard").get("leaderboard"), [])
    mine = _safe(lambda: next((r for r in board if (r.get("score") or {}).get("company_id") == company_id), None), None) or {}
    score = mine.get("score") or {}

    facts: dict[str, Any] = {
        "tick": tick, "epoch": epoch, "ticks_left": None if tick is None else max(0, MATCH_END_TICK - tick),
        "company_id": company_id,
        "cash": _num(pulse.get("cash")), "debt": _num(pulse.get("credit_debt")),
        "rank": mine.get("rank"), "teams": len(board) if board else None,
        "beamed_rev": _num(pulse.get("beamed_power_revenue_usd")), "compute_rev": _num(pulse.get("orbital_compute_revenue_usd")),
        "revenue_per_tick": _safe(lambda: _revenue_per_tick(ledger, epoch), None),
        "weather": _safe(lambda: (pulse.get("home_weather") or {}).get("clearance"), None),
        "assemblies": _safe(lambda: _assemblies(pulse), []),
        "flights": _safe(lambda: _flights(ledger), {"total": 0, "failed": 0, "last_outcome": None, "last_tick": None}),
        "market": _safe(lambda: _market(ledger), {}),
        "listings": _safe(lambda: _listings(ledger, company_id), {"total": 0, "ours": [], "software_median": None}),
        "rfps": _safe(lambda: _rfps(ledger, tick), {"total": 0, "open": []}),
        "data": _data(ledger, epoch, cursor.get("eviction_gaps")),
    }
    for key, src in SCORE_KEYS.items():
        facts[key] = score.get(src)
    return facts


def view(agent: str, facts: dict) -> dict:
    """Need-to-know projection of the facts for one agent, decided by its charter `reads` grants.

    Everyone: `company` summary. CFO: cash + debt (CEO: only `cash_total`). VP Launch: every assembly + flights.
    VP Orbital: off-Earth assemblies. VP Infra: asset health bands, stream `data`, running `costs`.
    VP Markets / Ventures: market, listings, rfps. CFO: sector `prices` and `costs` only.
    """
    def can(resource: str) -> bool:
        try:
            return charters.can_read(agent, resource)
        except KeyError:  # unknown agent: company summary only
            return False

    out: dict[str, Any] = {"company": {k: facts.get(k) for k in COMPANY_KEYS}}
    if can("cash"):
        out["cash"], out["debt"] = facts.get("cash"), facts.get("debt")
    elif can("cash_totals"):
        out["cash_total"] = facts.get("cash")

    assemblies = facts.get("assemblies") or []
    if can("telemetry:own_fleet"):
        out["assemblies"] = list(assemblies)
    elif can("telemetry:assets"):
        out["assemblies"] = [a for a in assemblies if a.get("off_earth")]
    elif can("asset_health_bands"):
        out["assemblies"] = [{"assembly_id": a.get("assembly_id"), "health_band": health_band(a)} for a in assemblies]
    if can("flight_traces"):
        out["flights"] = facts.get("flights") or {}

    if can("market_data"):
        out["market"], out["listings"], out["rfps"] = facts.get("market") or {}, facts.get("listings") or {}, facts.get("rfps") or {}
    elif can("prices"):
        out["prices"] = {name: s.get("price") for name, s in (facts.get("market") or {}).items()}

    if can("infra_health"):
        out["data"] = facts.get("data") or {}
    if can("costs") or can("infra_costs"):
        out["costs"] = {"dsn_cost": facts.get("dsn_cost")}
    return out
