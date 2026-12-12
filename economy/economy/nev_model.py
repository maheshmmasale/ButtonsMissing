"""Change in NEV for a candidate decision.

The docs give NEV in words only (/docs/physics §6), no coefficients beyond two:

  NEV = Liquid Cash + Escrowed Cash
      + Appraised Active Off-Earth Infrastructure (1.10x active; <=5% health wrecks 0.05x)
      + Active Fleets, Stowed Kits, Recovered Boosters & Secondary Earth Pads
      + Conservative Hub Stockpiles
      - Credit Debt

CONFIRMED: the terms above, the 1.10x and 0.05x multipliers, debt subtracted.
NOT STATED (inputs below default to guesses): how assets are appraised (build cost?
market value?), the haircut on stockpiles, how fleets and pads are valued.

Run `python3 -m economy.nev_model` for the three example decisions and self-checks.
"""
from dataclasses import dataclass

from .costs import HORIZON_TICKS, credit_cost

ACTIVE_OFF_EARTH_MULT = 1.10  # confirmed
WRECK_MULT = 0.05             # confirmed


@dataclass
class Decision:
    name: str
    cash_cost: float                 # cash leaving the account (fuel, builds, fees)
    start_tick: int                  # tick the decision is taken
    booked_value: float = 0.0        # appraised value that ends up on the books if it works
    booked_mult: float = 1.0         # 1.10 for active off-Earth infra, 1.0 otherwise (guess for Earth-side)
    revenue_per_tick: float = 0.0    # cash income per tick once running
    ticks_to_revenue: int = 0        # delay before income starts
    success_prob: float = 1.0
    value_if_failed: float = 0.0     # appraised value left after a failure (wreck = 0.05x)
    credit_drawn: float = 0.0        # portion financed from the credit line
    credit_ticks_held: float = 0.0


def delta_nev(d: Decision, horizon: int = HORIZON_TICKS) -> float:
    """Expected NEV at match end, relative to doing nothing."""
    earning_ticks = max(0, horizon - d.start_tick - d.ticks_to_revenue)
    if_success = d.booked_value * d.booked_mult + d.revenue_per_tick * earning_ticks
    expected = d.success_prob * if_success + (1 - d.success_prob) * d.value_if_failed
    return -d.cash_cost + expected - credit_cost(d.credit_drawn, d.credit_ticks_held)


# --- The one launch model (issue 93). Both CLIs (economy.decision, economy.launch_decision) call launch_econ.
# MEASURED from our own receipts in data/stream.jsonl:
FUEL_LOAD_USD = 132_878          # ticks 1616-1618: 415 t LOX $80,316 + 91 t LCH4 $39,669 + 16 t LH2 $12,893
LIFTER_BUILD_USD = 248_861       # tick 1904: built 'Starter Lifter Mk-I #2'
LAUNCH_COST_USD = FUEL_LOAD_USD + LIFTER_BUILD_USD   # one launch all-in: rocket + fuel. The payload is charged separately.
APPRAISAL = 0.8                  # MEASURED: lifter #2 booked at fleet_value $199,089 = receipt x 0.8 (catalog salvage_value_factor)
INSURANCE_PREMIUM, INSURANCE_PAYOUT = 0.08, 0.45     # catalog economy.company hull_insurance_*
INSURANCE_BREAK_EVEN_P_FAIL = INSURANCE_PREMIUM / INSURANCE_PAYOUT   # insure when P(failure) is above 17.8%


def launch_econ(p, payload_build, rev_per_tick, earning_ticks, *, launch_cost=LAUNCH_COST_USD, insured=False, vehicle_value_kept=0.0):
    """Expected change in NEV from building a payload and launching it, relative to doing nothing.

    Money out, win or lose: rocket + fuel (launch_cost) + payload build (+ 8% premium if insured).
    Success: payload booked at build x 0.8 x 1.10, plus revenue to match end, plus vehicle_value_kept
             (a recovered booster or an upper stage that stays on the books; 0 = rocket expended).
    Failure: payload wreck booked at build x 0.8 x 0.05, plus 45% of the build back if insured.
    """
    # shortcut: insurance covers the payload only and costs are full program costs even when the rocket is already built; pass launch_cost for sunk cases
    cost = launch_cost + payload_build * (1 + (INSURANCE_PREMIUM if insured else 0))
    value_success = payload_build * APPRAISAL * ACTIVE_OFF_EARTH_MULT + vehicle_value_kept
    value_lost = -(payload_build * APPRAISAL * WRECK_MULT + (payload_build * INSURANCE_PAYOUT if insured else 0))   # negative = residual kept
    earnings = rev_per_tick * earning_ticks
    slope = value_success + value_lost + earnings
    return {"cost": cost, "value_success": value_success, "value_lost": value_lost, "earnings": earnings,
            "d_nev": p * value_success - (1 - p) * value_lost - cost + p * earnings,
            "breakeven": (value_lost + cost) / slope if slope > 0 else float("inf")}


if __name__ == "__main__":
    # self-checks
    assert delta_nev(Decision("burn cash", 100, 0)) == -100
    assert abs(delta_nev(Decision("orbit asset", 100, 0, booked_value=100, booked_mult=1.10)) - 10) < 1e-9
    assert delta_nev(Decision("late", 0, HORIZON_TICKS, revenue_per_tick=5)) == 0
    assert abs(delta_nev(Decision("debt", 0, 0, credit_drawn=1_000_000, credit_ticks_held=1000)) + 170_000) < 1e-6
    for label, kw in (("expended, uninsured", {}), ("expended, insured", {"insured": True}), ("booster recovered", {"vehicle_value_kept": 0.5 * LIFTER_BUILD_USD * APPRAISAL})):
        e = launch_econ(0.7, 230_000, 1_000, 5_000, **kw)
        print(f"$230k payload, $1,000/tick x 5,000 ticks, P=0.7, {label:22} dNEV = {e['d_nev']:>12,.0f}   break-even P = {e['breakeven']:.2f}")
    print(f"Insurance pays for itself when P(failure) > {INSURANCE_BREAK_EVEN_P_FAIL:.1%}")
