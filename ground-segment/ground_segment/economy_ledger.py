"""Thin ledger adapter for astrokit.economy (issue #8): NEV from the ledger, logged bid decisions.

Read-only against GroundStore's public API (get_cache, query_receipts); writes only a structured log line.
The pure maths lives in astrokit/astrokit/economy.py (stdlib only).
"""

from __future__ import annotations

from typing import Any, Mapping

try:
    from astrokit import economy as eco
except ImportError as exc:  # astrokit/ must be on PYTHONPATH until #11 merges the two packages
    raise ImportError("economy_ledger needs astrokit on PYTHONPATH (repo-root astrokit/ directory)") from exc

from .db import GroundStore
from .log import log_event

# Telemetry field names for escrow are NOT confirmed (docs only name cash, credit_debt, revenue).
_ESCROW_KEYS = ("escrowed_cash", "escrow_cash", "escrow_usd", "escrow")


def _first_num(d: Mapping[str, Any], keys: tuple[str, ...]) -> float | None:
    for k in keys:
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def ledger_assets(telem: Mapping[str, Any], asset_values: Mapping[str, float] | None = None) -> list[eco.Asset]:
    """Classify telemetry assemblies: Earth-side or in-transit -> fleet; settled off-Earth -> active infra.
    asset_values maps assembly_id -> base appraisal in USD (the 'appraised' basis is a caller parameter)."""
    values = asset_values or {}
    out = []
    for a in telem.get("assemblies") or []:
        node = str(a.get("node_id") or "")
        kind = "fleet" if a.get("in_transit") or node.startswith("earth_") or not node else "infra"
        health = a.get("health")
        out.append(eco.Asset(str(a.get("assembly_id", "")), kind, float(health) if isinstance(health, (int, float)) else 1.0,
                             values.get(str(a.get("assembly_id", "")))))
    return out


def ledger_nev(
    store: GroundStore,
    params: eco.NevParams = eco.NevParams(),
    asset_values: Mapping[str, float] | None = None,
    stockpiles_t: Mapping[str, float] | None = None,
    mid_prices: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """NEV breakdown computed from the latest ledger telemetry. None when there is no telemetry yet."""
    telem = (store.get_cache("latest_telemetry") or {}).get("data")
    if not telem or telem.get("cash") is None:
        return {"nev_usd": None, "reason": "no telemetry_pulse recorded yet"}
    b = eco.nev_breakdown(
        cash=float(telem["cash"]),
        debt=float(telem.get("credit_debt") or 0.0),
        escrow=_first_num(telem, _ESCROW_KEYS),
        assets=ledger_assets(telem, asset_values),
        stockpiles_t=stockpiles_t,
        mid_prices=mid_prices,
        params=params,
    )
    b["tick"] = telem.get("tick")
    # The server's own number (whoami / telemetry) is the reconciliation target, never an input.
    server = _first_num(telem, ("net_economic_value",))
    if server is None:
        server = _first_num((store.get_cache("whoami") or {}).get("data") or {}, ("net_economic_value",))
    b["server_nev_usd"] = server
    b["delta_vs_server_usd"] = None if server is None else b["nev_usd"] - server
    return b


def decide_and_log_bid(rfp_id: str, ceiling: float, cost: float, **kwargs: Any) -> eco.BidDecision:
    """Price a bid and emit the decision with its margin math as a structured log line (the #8 evidence)."""
    decision = eco.price_rfp_bid(rfp_id, ceiling, cost, **kwargs)
    log_event("economy", "rfp_bid_decision", **decision.log_fields())
    return decision


def find_bid_receipts(store: GroundStore, rfp_id: str, limit: int = 200) -> list[dict[str, Any]]:
    """Receipts whose payload or summary mentions rfp_id (the evidence that the bid was accepted/rejected)."""
    return [r for r in store.query_receipts(limit=limit) if rfp_id in r["summary"] or rfp_id in str(r.get("data"))]
