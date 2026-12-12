"""Every known cost, with units and frequency.

status: "confirmed" = stated in the hackathon docs (page named in `source`);
        "inferred"  = our reading of the docs, not stated outright;
        "unknown"   = value lives on the live server (GET /v1/catalog), fill in later.
Run `python3 -m economy.costs` to print the table.
"""
import math

from .horizon import END_TICK as HORIZON_TICKS   # one horizon for every module (issue 92)

CREDIT_FEE = 0.02               # confirmed, /docs/actions draw_credit
CREDIT_INTEREST_PER_TICK = 0.00015  # confirmed rate; simple vs compound is NOT stated
EARTH_ASK_MULT = 1.07           # confirmed, /docs/physics §6 (ask = 1 + spread/2)
AMM_K = {"propellant": 0.00026, "other": 0.0052}  # confirmed constants, /docs/physics §6

COSTS = [
    # (item, value, unit, frequency, status, source)
    ("Earth spot buy (fuel, materials)", "mid x 1.07 x AMM impact x regional mult", "USD/t", "per spot_trade", "confirmed", "/docs/physics §6"),
    ("Earth spot mid prices", None, "USD/t", "live", "unknown", "GET /v1/catalog .spot_prices_by_hub"),
    ("Regional multipliers", None, "x", "per spaceport", "unknown", "GET /v1/catalog .earth_spaceports[] propellant_cost_mult, manufacturing_cost_mult"),
    ("Full starter fuel load", "415 t LOX + 91 t LCH4 + 16 t LH2", "t", "per launch of starter lifter", "confirmed", "/quickstart"),
    ("Selling non-export goods to Earth", 0.50, "x price (scrap haircut)", "per spot_trade sell", "confirmed", "/docs/physics §6"),
    ("Orderbook clearing fee", 0.005, "fraction of trade (50 bps)", "per fill", "confirmed", "/docs/physics §6"),
    ("Credit origination fee", CREDIT_FEE, "fraction of amount drawn", "per draw_credit", "confirmed", "/docs/actions"),
    ("Credit interest", CREDIT_INTEREST_PER_TICK, "fraction of debt", "per tick (15.1% per 1,000 ticks, simple)", "confirmed", "/docs/actions"),
    ("Secondary Earth pad", 650_000, "USD", "one-off, 12 ticks to operational", "confirmed", "/docs/actions build_earth_pad"),
    ("Ground dish (150 Mbps) on a pad", 250_000, "USD", "one-off, optional", "confirmed", "/docs/actions build_earth_pad"),
    ("Earth surface transfer", 0.08, "USD per tonne-km", "per transfer, 2-10 ticks", "confirmed", "/docs/actions"),
    ("Flight test stand (HITL)", 2_000, "USD", "per run (max 16 runs / 10 ticks)", "confirmed", "/docs/protocol"),
    ("Autonomy test stand (HITL)", 750, "USD", "per run", "confirmed", "/docs/protocol"),
    ("Telemetry pull, compact", "0 for 2 per 16 ticks, then 150-5,000", "USD", "per excess pull", "confirmed", "/docs/protocol"),
    ("Telemetry pull, full (/v1/company/state)", "0 for 1 per 32 ticks, then 2,500-25,000", "USD", "per excess pull", "confirmed", "/docs/protocol"),
    ("Build insurance", 0.08, "fraction of build cost (pays 45% on loss)", "per insured build", "confirmed", "/docs/actions build_assembly"),
    ("Rebuilding Stage 1 with a recovered booster", -0.62, "fraction of Stage 1 build cost", "per rebuild", "confirmed", "/docs/actions, /resources"),
    ("Module / blueprint build costs", None, "USD", "per build (Earth cash builds x manufacturing_cost_mult)", "unknown", "GET /v1/catalog"),
    ("Repair with co-located structural_parts", 0, "USD", "per repair", "confirmed", "/docs/actions"),
    ("Repair on Earth (cash pad rate)", None, "USD", "per repair", "unknown", "not on the pages"),
    ("RFP performance bond", 0.10, "fraction (escrowed, base not stated)", "per bid", "confirmed", "/docs/actions submit_rfp_bid"),
    ("Rival pad / relay / depot / shipyard fees", None, "USD", "per use, set by owner tariff", "unknown", "live tariffs"),
    ("WebSocket stream, whoami, catalog, market data, actions POST", 0, "USD", "always", "confirmed", "/docs/protocol"),
]


def amm_avg_multiplier(tonnes: float, k: float) -> float:
    """Average price multiplier for buying `tonnes` in one go.

    INFERRED: docs say "continuous path-independent exponential AMM impact" and give k,
    not the formula. This assumes marginal price = exp(k*q), so the average over the
    order is (exp(kQ)-1)/(kQ). Check against one real receipt before trusting it.
    """
    x = k * tonnes
    return 1.0 if x == 0 else (math.exp(x) - 1) / x


def earth_buy_cost(mid_price: float, tonnes: float, regional_mult: float = 1.0, k: float = AMM_K["propellant"]) -> float:
    return mid_price * EARTH_ASK_MULT * amm_avg_multiplier(tonnes, k) * regional_mult * tonnes


def credit_cost(amount: float, ticks_held: float) -> float:
    """Fee plus interest on a credit draw. Simple interest (compounding not stated in docs)."""
    return amount * (CREDIT_FEE + CREDIT_INTEREST_PER_TICK * ticks_held)


if __name__ == "__main__":
    for item, value, unit, freq, status, source in COSTS:
        print(f"[{status:9}] {item}: {value if value is not None else '?'} {unit} | {freq} | {source}")
