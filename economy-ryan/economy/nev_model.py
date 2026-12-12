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


# --- Example decisions -------------------------------------------------------
# Every dollar figure marked ASSUMED is a placeholder until GET /v1/catalog is read.
ASSUMED = {
    "fuel_load_usd": 700_000,        # ASSUMED: full starter fuel load at Earth ask
    "payload_build_usd": 1_500_000,  # ASSUMED: compute cluster + power + radiators
    "stage1_build_usd": 1_200_000,   # ASSUMED: Stage 1 share of a lifter rebuild
    "launch_success": 0.7,           # ASSUMED: first-flight odds
}
COMPUTE_REV_PER_TICK = 4.5 * 620     # confirmed: 4.5 PFLOPs x $620/PFLOP-tick, uncrowded market


def examples(now_tick: int = 0) -> list[tuple[str, float]]:
    a = ASSUMED
    payload_wreck = a["payload_build_usd"] * WRECK_MULT

    def launch(tick, p):
        return Decision("launch compute payload", a["fuel_load_usd"] + a["payload_build_usd"], tick,
                        booked_value=a["payload_build_usd"], booked_mult=ACTIVE_OFF_EARTH_MULT,
                        revenue_per_tick=COMPUTE_REV_PER_TICK, ticks_to_revenue=5,
                        success_prob=p, value_if_failed=payload_wreck)

    pad = Decision("build 2nd Earth pad", 650_000, now_tick, booked_value=650_000)  # ASSUMED appraised at cost
    recover = Decision("recover Stage 1 (per flight)", 5 * 2_000, now_tick,          # 5 extra test-stand runs
                       booked_value=0.62 * a["stage1_build_usd"], success_prob=0.5)  # saving on next rebuild
    return [
        ("Launch now (70% success)", delta_nev(launch(now_tick, a["launch_success"]))),
        ("Wait 300 ticks to qualify (90% success)", delta_nev(launch(now_tick + 300, 0.9))),
        ("Build 2nd Earth pad (appraised at cost, no revenue)", delta_nev(pad)),
        ("Recover Stage 1 (50% landing odds)", delta_nev(recover)),
    ]


if __name__ == "__main__":
    # self-checks
    assert delta_nev(Decision("burn cash", 100, 0)) == -100
    assert abs(delta_nev(Decision("orbit asset", 100, 0, booked_value=100, booked_mult=1.10)) - 10) < 1e-9
    assert delta_nev(Decision("late", 0, HORIZON_TICKS, revenue_per_tick=5)) == 0
    assert abs(delta_nev(Decision("debt", 0, 0, credit_drawn=1_000_000, credit_ticks_held=1000)) + 170_000) < 1e-6
    for label, dn in examples():
        print(f"{label:55} dNEV = {dn:>14,.0f} USD")
