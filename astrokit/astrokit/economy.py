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
from datetime import datetime
from typing import Any, Mapping, Sequence

# ---- [C] constants -----------------------------------------------------------
ACTIVE_INFRA_MULT = 1.10          # appraised active off-Earth infrastructure
WRECK_HEALTH = 0.05               # health <= this is an orbital wreck
WRECK_MULT = 0.05
SPOT_ASK_OVER_MID = 1.07          # 1 + bid_ask_spread/2
AMM_K_CHEMICAL = 0.00026
AMM_K_BULK = 0.0052               # xenon / metals / parts
SCRAP_HAIRCUT = 0.50              # non-export goods sold to Earth
INVENTORY_LIQUIDATION = 0.85      # catalog economy.company.inventory_liquidation_factor: hub/pad stockpiles in NEV
SURFACE_INVENTORY_LIQUIDATION = 0.08   # catalog surface_inventory_liquidation_factor: stock sitting on a surface outpost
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
    # [C] catalog: hub/pad stockpiles book at tonnes * mid_price * 0.85 (pass SURFACE_INVENTORY_LIQUIDATION for surface stock)
    stockpile_mult: float = INVENTORY_LIQUIDATION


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


def gate_actions(actions: Sequence[Mapping[str, Any]], now: datetime, cutoff: datetime) -> tuple[list, list]:
    """Split actions into (allowed, blocked). From `cutoff` on, illiquid spending is blocked;
    sells, repays, cancels and everything liquid still go through."""
    if now.tzinfo is None or cutoff.tzinfo is None:
        raise ValueError("now and cutoff must be timezone-aware")
    if now < cutoff:
        return list(actions), []
    allowed = [a for a in actions if not is_illiquid_spend(a)]
    return allowed, [a for a in actions if is_illiquid_spend(a)]


# ---- economic validator for swarm proposals (issue 96) -------------------------
# All [P]: thresholds proposed in issue 96, to be mirrored in the orchestrator's static spec.
MATCH_END_TICK = 10_080           # catalog meta.default_match_ticks (same number as economy/economy/horizon.py)
RESERVE_FLOOR_USD = 400_000       # one fuel load + one lifter rebuild + stand runs + margin
ENVELOPES_USD = {"revenue_asset": 700_000, "launch": 400_000, "hitl": 40_000, "p2p_buy": 50_000, "rfp_bond": 100_000, "pad": 0}
INFRA_APPRAISAL = 0.88            # cost x 0.8 x 1.10: a deployed asset books BELOW what it cost, until a real one says otherwise
MAX_CREDIT_PAYBACK_TICKS = 500


def econ_check(proposal: Mapping[str, Any], cash: float, spent_by_envelope: Mapping[str, float], ticks_left: float,
               reserve: float = RESERVE_FLOOR_USD, appraisal: float = INFRA_APPRAISAL) -> tuple[bool, str]:
    """(ok, reason with the numbers) for one spend proposal. Fails closed: an unknown envelope is rejected.

    proposal keys: envelope, cost_usd; for anything meant to earn: p_success, rev_per_tick, ticks_to_revenue,
    build_usd, fuel_usd, lifter_loss_usd; for draw_credit: kind, payback_ticks. envelope_usd, when given, is the part of
    cost_usd that counts against the envelope (an RFP bid reserves delivery cost + bond, but only the bond is "RFP bonds")."""
    env, cost = proposal.get("envelope"), float(proposal.get("cost_usd", 0))
    charge = float(proposal.get("envelope_usd", cost))
    if env not in ENVELOPES_USD:
        return False, f"unknown spend envelope {env!r}"
    if cash - cost < reserve:
        return False, f"cash after spend ${cash - cost:,.0f} is below the ${reserve:,.0f} reserve"
    used = float(spent_by_envelope.get(env, 0))
    if used + charge > ENVELOPES_USD[env]:
        return False, f"{env} envelope: ${used:,.0f} spent + ${charge:,.0f} is over the ${ENVELOPES_USD[env]:,.0f} cap"
    if proposal.get("kind") == "draw_credit" and float(proposal.get("payback_ticks", math.inf)) > MAX_CREDIT_PAYBACK_TICKS:
        return False, f"credit pays back in {proposal.get('payback_ticks', 'unknown')} ticks, over the {MAX_CREDIT_PAYBACK_TICKS} limit"
    if "rev_per_tick" in proposal:
        p = float(proposal.get("p_success", 1.0))
        earn = p * proposal["rev_per_tick"] * max(0.0, ticks_left - proposal.get("ticks_to_revenue", 0))
        lose = (1 - appraisal * p) * proposal.get("build_usd", 0) + proposal.get("fuel_usd", 0) + proposal.get("lifter_loss_usd", 0)
        if earn <= lose:
            return False, f"NEV-negative to match end: earns ${earn:,.0f} in {ticks_left:,.0f} ticks, loses ${lose:,.0f}"
        return True, f"ok: earns ${earn:,.0f}, loses ${lose:,.0f}, cash after ${cash - cost:,.0f}"
    return True, f"ok: cash after ${cash - cost:,.0f}, {env} envelope ${used + charge:,.0f} of ${ENVELOPES_USD[env]:,.0f}"


# ---- end-of-match playbook (issue 97) ------------------------------------------
ENDGAME_TICKS = 600               # the last ~25 minutes: mistakes here cannot be earned back
LH2_BUY_WINDOW_TICKS = 20         # LH2 boils off 0.22%/tick, so buy it right before the launch that burns it
REPAY_DEBT_TICKS = 50


def endgame_check(action: Mapping[str, Any], ticks_left: float, ticks_to_launch: float | None = None) -> tuple[bool, str]:
    """(ok, reason) for one action under the end-of-match rules. New launches are judged by econ_check, which
    already turns negative as ticks_left shrinks."""
    kind = action.get("kind")
    if kind == "spot_trade" and action.get("commodity") == "lh2" and float(action.get("delta_tonnes", 0)) > 0:
        if ticks_to_launch is None or ticks_to_launch > LH2_BUY_WINDOW_TICKS:
            return False, f"buy LH2 only within {LH2_BUY_WINDOW_TICKS} ticks of launch (boil-off 0.22%/tick)"
    if ticks_left > ENDGAME_TICKS:
        return True, "ok: not end-game yet"
    if kind in ("submit_rfp_bid", "propose_p2p_contract", "propose_consortium"):
        return False, "end-game: no new bids or contracts that could default before match end"
    if kind == "spot_trade" and float(action.get("delta_tonnes", 0)) < 0:
        return False, f"end-game: do not dump stockpiles (sold at {SCRAP_HAIRCUT}x, booked in NEV at {INVENTORY_LIQUIDATION}x)"
    if kind in ("spot_trade", "post_market_order") and is_illiquid_spend(action):
        return False, f"end-game: buying stock loses about 21% of NEV on the spot (paid {SPOT_ASK_OVER_MID}x mid, booked {INVENTORY_LIQUIDATION}x)"
    return True, "ok"


def endgame_todo(ticks_left: float, debt: float) -> list[str]:
    """What the operator should be doing right now; empty before the end-game."""
    if ticks_left > ENDGAME_TICKS:
        return []
    todo = ["END-GAME MODE: keep assets healthy (5% health or less is booked at 0.05x); no new bids, no stockpile dumps"]
    if debt > 0 and ticks_left <= REPAY_DEBT_TICKS:
        todo.append(f"repay ${debt:,.0f} credit debt now (debt is subtracted from NEV)")
    return todo
