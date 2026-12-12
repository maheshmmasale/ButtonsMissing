"""Economy maths for issue #8: NEV breakdown, spot/export/P2P pricing, RFP bid pricing, spend gate.

Pure stdlib. Every number is tagged:
  [C] stated in /docs/physics section 6 or /docs/actions
  [P] an explicit PARAMETER because the docs leave the value undefined ("appraised",
      "conservative", ...). Defaults are conservative placeholders, never presented as fact;
      every breakdown lists which [P] values it used under "assumed_parameters".
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Any, Mapping, Sequence

# ---- [C] constants -----------------------------------------------------------
ACTIVE_INFRA_MULT = 1.10          # appraised active off-Earth infrastructure
WRECK_HEALTH = 0.05               # health <= this is an orbital wreck
WRECK_MULT = 0.05
SPOT_ASK_OVER_MID = 1.07          # 1 + bid_ask_spread/2
AMM_K_CHEMICAL = 0.00026
AMM_K_BULK = 0.0052               # xenon / metals / parts
SCRAP_HAIRCUT = 0.50              # non-export goods sold to Earth
EXPORT_CURVE_SLOPE = 0.65         # P = P_base / (1 + 0.65 Q/Q_cap)
EXPORT_BASE_USD = {               # per unit, from /docs/physics 6
    "beamed_energy": 480.0,       # $/MWh
    "orbital_compute": 620.0,     # $/PFLOP-tick
    "zero_g_manufacturing": 175_000.0,   # $/t ZBLAN index
    "rare_metals": 105_000.0,     # $/t PGMs index
}
P2P_FEE = 0.005                   # 50 bps clearing fee
RFP_BID_MIN_FRAC = 0.35           # ask_payout in [35%, 100%] of ceiling
RFP_BID_MAX_FRAC = 1.00
RFP_BOND_FRAC = 0.10              # escrowed performance bond; base (ask vs ceiling) NOT stated


# ---- NEV ---------------------------------------------------------------------
@dataclass(frozen=True)
class NevParams:
    """The [P] knobs. Change them when the live catalog/whoami reveals the real rules."""
    # [P] how an infra asset's base value is obtained: caller supplies base_value_usd per asset
    #     (build cost? market value?). This only sets the fallback for assets with no value given.
    default_asset_value_usd: float = 0.0
    # [P] multiplier on Earth-side/in-transit fleets, kits, recovered boosters, secondary pads
    fleet_value_mult: float = 1.0
    # [P] "conservative" haircut on hub stockpiles: value = tonnes * mid_price * this
    stockpile_mult: float = SCRAP_HAIRCUT


@dataclass(frozen=True)
class Asset:
    asset_id: str
    kind: str                     # "infra" (active off-Earth) | "fleet" | "kit" | "booster" | "pad"
    health: float = 1.0
    base_value_usd: float | None = None   # None -> unvalued (counted as default_asset_value_usd)


def asset_value(a: Asset, p: NevParams) -> tuple[float, bool]:
    """(NEV contribution, was_valued). [C] multipliers only apply to infra; the rest is [P]."""
    valued = a.base_value_usd is not None
    base = a.base_value_usd if valued else p.default_asset_value_usd
    if a.kind == "infra":
        mult = WRECK_MULT if a.health <= WRECK_HEALTH else ACTIVE_INFRA_MULT
    else:
        mult = p.fleet_value_mult
    return base * mult, valued


def stockpile_value(stock_t: Mapping[str, float], mid_usd_per_t: Mapping[str, float], p: NevParams) -> tuple[float, list[str]]:
    total, missing = 0.0, []
    for commodity, tonnes in stock_t.items():
        mid = mid_usd_per_t.get(commodity)
        if mid is None:
            missing.append(commodity)
            continue
        total += tonnes * mid * p.stockpile_mult
    return total, missing


def nev_breakdown(
    cash: float,
    debt: float,
    escrow: float | None = None,
    assets: Sequence[Asset] = (),
    stockpiles_t: Mapping[str, float] | None = None,
    mid_prices: Mapping[str, float] | None = None,
    params: NevParams = NevParams(),
) -> dict[str, Any]:
    """NEV = cash + escrow + infra + fleets/kits/boosters/pads + stockpiles - debt  ([C] formula)."""
    infra = other = 0.0
    unvalued: list[str] = []
    for a in assets:
        v, valued = asset_value(a, params)
        if not valued:
            unvalued.append(a.asset_id)
        if a.kind == "infra":
            infra += v
        else:
            other += v
    stock, missing_prices = stockpile_value(stockpiles_t or {}, mid_prices or {}, params)
    esc = escrow or 0.0
    nev = cash + esc + infra + other + stock - debt
    assumed = ["stockpile_mult=%.2f" % params.stockpile_mult, "fleet_value_mult=%.2f" % params.fleet_value_mult]
    if escrow is None:
        assumed.append("escrow unknown -> 0")
    if unvalued:
        assumed.append("%d asset(s) unvalued -> %.0f each" % (len(unvalued), params.default_asset_value_usd))
    if missing_prices:
        assumed.append("no mid price for: " + ",".join(sorted(missing_prices)) + " -> 0")
    return {
        "nev_usd": nev,
        "cash_usd": cash,
        "escrow_usd": esc,
        "infra_usd": infra,
        "fleet_etc_usd": other,
        "stockpile_usd": stock,
        "debt_usd": debt,
        "assets_usd": infra + other + stock,
        "unvalued_assets": unvalued,
        "assumed_parameters": assumed,
    }


# ---- market maths ------------------------------------------------------------
def spot_buy_cost(mid: float, tonnes: float, k: float, region_mult: float = 1.0) -> float:
    """Cost of buying `tonnes` at Earth. [C] ask = 1.07 x mid, exponential AMM impact, regional mult.
    [P] ASSUMPTION: marginal price rises as ask*exp(k*q) from 0, integrated over the order
    (path-independent); the docs give the form but not the integration. Tonnes <= 500 per trade."""
    if tonnes <= 0:
        return 0.0
    ask = mid * SPOT_ASK_OVER_MID * region_mult
    return ask * tonnes if k == 0 else ask * math.expm1(k * tonnes) / k


def spot_sell_proceeds(mid: float, tonnes: float, is_export: bool = False, export_price: float | None = None,
                       region_mult: float = 1.0) -> float:
    """Proceeds selling to Earth. Non-exports take the [C] 0.50x scrap haircut (on mid, [P] before
    region mult); exports must come with the curve price from export_unit_price()."""
    if is_export:
        if export_price is None:
            raise ValueError("export sales need export_price (see export_unit_price)")
        return export_price * tonnes
    return mid * SCRAP_HAIRCUT * tonnes * region_mult


def export_unit_price(base: float, q: float, q_cap: float) -> float:
    """[C] P = P_base / (1 + 0.65 Q / Q_cap(tick)). Q_cap varies per tick: pass the current value."""
    return base / (1.0 + EXPORT_CURVE_SLOPE * max(q, 0.0) / q_cap)


def export_revenue(base: float, q: float, q_cap: float) -> float:
    """Conservative revenue: the whole tick's quantity clears at the final (lowest) price.
    [P] ASSUMPTION; the marginal-integral reading would be higher."""
    return export_unit_price(base, q, q_cap) * q


def p2p_net(gross: float) -> float:
    """[C] 50 bps clearing fee taken from the traded value."""
    return gross * (1.0 - P2P_FEE)


# ---- RFP bid pricing ---------------------------------------------------------
@dataclass(frozen=True)
class BidDecision:
    rfp_id: str
    bid: bool
    ask_payout: float | None
    ceiling: float
    cost: float
    margin: float | None          # (ask - cost) / cost
    bond_escrow: float | None
    expected_profit: float | None
    reason: str
    math: list[str] = field(default_factory=list)

    def action(self) -> dict[str, Any] | None:
        """The submit_rfp_bid action body ([C] fields: rfp_id, ask_payout), or None for no-bid."""
        return {"kind": "submit_rfp_bid", "rfp_id": self.rfp_id, "ask_payout": round(self.ask_payout, 2)} if self.bid else None

    def log_fields(self) -> dict[str, Any]:
        return {"rfp_id": self.rfp_id, "bid": self.bid, "ask_payout": self.ask_payout, "ceiling": self.ceiling,
                "cost": self.cost, "margin": self.margin, "bond_escrow": self.bond_escrow,
                "expected_profit": self.expected_profit, "reason": self.reason, "math": self.math}


def price_rfp_bid(
    rfp_id: str,
    ceiling: float,
    cost: float,
    target_margin: float = 0.20,     # [P] margin over cost we aim for
    min_margin: float = 0.05,        # [P] never bid below this margin
    win_prob: float = 1.0,           # [P] caller's estimate; 1.0 = optimistic (reverse auction: lowest ask wins)
    bond_on: str = "ask",            # [P] "ask" | "ceiling": the 10% bond base is not stated
) -> BidDecision:
    """Margin math for a sealed reverse-auction bid. Lower ask wins, so we bid cost*(1+target) clamped
    into the [C] 35%..100%-of-ceiling window, and refuse when even min_margin cannot fit under the ceiling."""
    lo, hi = RFP_BID_MIN_FRAC * ceiling, RFP_BID_MAX_FRAC * ceiling
    m = [f"cost={cost:,.0f} ceiling={ceiling:,.0f} window=[{lo:,.0f}, {hi:,.0f}]"]
    floor_ask = cost * (1 + min_margin)
    m.append(f"floor_ask = cost*(1+min_margin {min_margin:.0%}) = {floor_ask:,.0f}")
    if cost <= 0 or floor_ask > hi:
        return BidDecision(rfp_id, False, None, ceiling, cost, None, None, None,
                           "no bid: cost+min_margin exceeds the ceiling" if cost > 0 else "no bid: cost unknown", m)
    want = cost * (1 + target_margin)
    ask = min(max(want, floor_ask, lo), hi)
    m.append(f"ask = clamp(cost*(1+target {target_margin:.0%}) = {want:,.0f}, [{max(floor_ask, lo):,.0f}, {hi:,.0f}]) = {ask:,.0f}")
    bond = RFP_BOND_FRAC * (ask if bond_on == "ask" else ceiling)
    m.append(f"bond = {RFP_BOND_FRAC:.0%} of {bond_on} = {bond:,.0f} (escrowed; counts toward NEV)")
    profit = win_prob * (ask - cost)
    margin = (ask - cost) / cost
    m.append(f"margin = (ask-cost)/cost = {margin:.1%}; expected_profit = win_prob {win_prob:.2f} * {ask - cost:,.0f} = {profit:,.0f}")
    return BidDecision(rfp_id, True, ask, ceiling, cost, margin, bond, profit, "bid", m)


# ---- illiquid-spend gate -----------------------------------------------------
# [P] actions that turn cash into things NEV values below cost or that lock cash; edit as needed.
ILLIQUID_KINDS = frozenset({
    "build_assembly", "build_earth_pad", "commission_shipyard_build", "launch_transit",
    "propose_p2p_contract", "propose_consortium", "submit_rfp_bid",
})


def is_illiquid_spend(action: Mapping[str, Any]) -> bool:
    kind = action.get("kind")
    if kind in ILLIQUID_KINDS:
        return True
    if kind == "spot_trade":
        return float(action.get("delta_tonnes", 0)) > 0          # buying inputs: resold at 0.50x scrap
    if kind == "post_market_order":
        return action.get("side") == "buy"
    return False


def cutoff_today(now: datetime, hour: int = 14, tz_name: str = "America/Los_Angeles") -> datetime:
    """Today's cutoff as an aware datetime. [P] the timezone of '2 PM' is an assumption (venue: Mountain View?)."""
    from zoneinfo import ZoneInfo
    local = now.astimezone(ZoneInfo(tz_name))
    return datetime.combine(local.date(), time(hour), tzinfo=ZoneInfo(tz_name))


def gate_actions(actions: Sequence[Mapping[str, Any]], now: datetime, cutoff: datetime) -> tuple[list, list]:
    """Split actions into (allowed, blocked). From `cutoff` on, illiquid spending is blocked;
    sells, repays, cancels and everything liquid still go through."""
    if now.tzinfo is None or cutoff.tzinfo is None:
        raise ValueError("now and cutoff must be timezone-aware")
    if now < cutoff:
        return list(actions), []
    allowed = [a for a in actions if not is_illiquid_spend(a)]
    return allowed, [a for a in actions if is_illiquid_spend(a)]
