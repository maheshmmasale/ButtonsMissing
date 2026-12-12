"""Offline tests for economy.decision. Run: python3 tests/test_decision.py  (from economy/), or pytest."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from economy import decision as d  # noqa: E402

N = lambda v: d.Num(v, "GUESS", "test")
PORTS = [{"id": "home", "lat_deg": 0.0, "lon_deg": 0.0, "propellant_cost_mult": 1.22},
         {"id": "far_cheap", "lat_deg": 0.0, "lon_deg": 90.0, "propellant_cost_mult": 0.80},
         {"id": "next_door", "lat_deg": 0.0, "lon_deg": 0.1, "propellant_cost_mult": 0.80}]


def inputs(**over):
    inp = {"tick": 100, "age_s": 1.0, "home": "home", "ports": PORTS[:2], "fuel_t": {"lox": 415, "lch4": 91, "lh2": 16},
           "weather": {"clearance": "clear", "lightning_risk": 0.0, "wind_shear_ms": 5.0, "next_clear_eta_ticks": 0},
           "cash": N(4_000_000), "launch_cost": N(250_000), "ticks_left": N(4000), "payload_build": N(250_000), "fuel_home": N(130_000),
           "rev_per_tick": N(2_000), "lifter_value": N(160_000), "payload_appraised": N(200_000), "ticks_to_revenue": N(5),
           "stage1_build": N(100_000), "booster_booked": N(80_000), "landing_dev_cost": N(10_000),
           "rebuilds_before_deadline": N(1), "manufacturing_mult": N(1.25), "propellant_mult": N(1.22)}
    inp.update(over)
    inp["p_default"] = d.default_p(inp["weather"])
    return inp


def test_formula_and_break_even():
    assert d.expected_delta_nev(1.0, 100, 50, 30, 20) == 90
    assert d.expected_delta_nev(0.0, 100, 50, 30, 20) == -80
    p = d.break_even(100, 50, 30, 20)
    assert abs(d.expected_delta_nev(p, 100, 50, 30, 20)) < 1e-9
    assert d.break_even(0, 0, 10, 0) is None


def test_launch_with_revenue_is_positive_and_does_not_flip():
    r = d.launch_now(inputs(), p=0.6)
    assert r["best"] == "Launch now" and r["dnev"] > 0 and not r["flips"]
    assert [q for q, _, _ in r["sweep"]] == [0.3, 0.5, 0.7, 0.9]


def test_wreck_makes_the_verdict_negative():
    # no time left to earn, so a launch only risks the lifter: at P=0.3 launching loses NEV
    inp = inputs(ticks_left=N(0))
    r = d.launch_now(inp, p=0.3)
    assert r["options"]["Launch now"] < 0 and r["best"] == "Do not launch"
    # 0.05x wreck rule: failure loses the money spent, less the 5% wreck residual
    lost = -200_000 * 0.05
    assert abs(r["options"]["Launch now"] - (0.3 * 220_000 - 0.7 * lost - 250_000 - 250_000)) < 1e-6      # rocket+fuel AND the payload build


def test_answer_that_flips_says_depends():
    # a short clock puts the launch break-even inside the 0.3-0.9 sweep
    r = d.launch_now(inputs(ticks_left=N(205)), p=0.5)
    be = r["break_evens"]["Launch beats not launching above"]
    assert 0.3 < be < 0.9 and r["flips"] and r["verdict"].startswith("Depends on P(success)")


def test_waiting_costs_revenue_and_p_wait_can_flip_it():
    inp = inputs()
    now = d.launch_now(inp, p=0.5, wait_ticks=100)
    assert now["best"] == "Launch now"                                   # clear weather: waiting only loses revenue
    better_rocket = d.launch_now(inp, p=0.3, wait_ticks=100, p_wait=0.9)
    assert better_rocket["best"].startswith("Wait 100")
    assert 0.3 < better_rocket["break_evens"]["Launch now beats waiting above"] < 0.9


def test_bad_weather_lowers_default_p_and_scrub_is_zero():
    assert d.default_p({"clearance": "clear"}).value == 0.5
    assert d.default_p({"clearance": "caution", "lightning_risk": 0.2, "wind_shear_ms": 40}).value < 0.35
    assert d.default_p({"clearance": "scrub"}).value == 0.0


def test_scrub_means_wait_and_caution_discounts_now():
    scrub = inputs(weather={"clearance": "scrub", "next_clear_eta_ticks": 40})
    r = d.launch_now(scrub, p=0.6)
    assert r["best"] == "Wait 40 ticks, then launch" and list(r["options"].values())[0] == 0.0   # scrub aborts on the pad, no loss
    caution = d.launch_now(inputs(weather={"clearance": "caution", "next_clear_eta_ticks": 10}), p=0.6)
    now, wait = list(caution["options"].values())[:2]
    assert wait > now                                    # 10 ticks of revenue is cheaper than a 15% lower P


def test_clear_with_lightning_does_not_invent_a_better_window():
    # clearance 'clear', eta 0, some lightning risk: no forecast says waiting helps, so launching now wins
    r = d.launch_now(inputs(weather={"clearance": "clear", "lightning_risk": 0.09, "next_clear_eta_ticks": 0}), p=0.5)
    assert r["best"] == "Launch now" and not r["flips"]


def test_rocket_is_not_double_counted_on_failure():
    # the launch cost already includes the rocket: fleet value must not change the answer at all
    cheap, dear = d.launch_now(inputs(lifter_value=N(0)), p=0.0), d.launch_now(inputs(lifter_value=N(10_000_000)), p=0.0)
    assert cheap["options"] == dear["options"]
    # certain failure: lose the all-in $250k launch (fuel is inside it, not added) and the $250k payload, keep 0.05x of the appraised hardware
    assert abs(cheap["options"]["Launch now"] - (-250_000 - 250_000 + 0.05 * 200_000)) < 1e-6
    assert d.launch_now(inputs(fuel_home=N(9_000_000)), p=0.0)["options"] == cheap["options"]


def test_cash_floor_is_flagged():
    r = d.launch_now(inputs(cash=N(300_000)), p=0.6)
    assert any("BELOW FLOOR" in n for n in r["notes"])
    assert any("OK" in n for n in d.launch_now(inputs(), p=0.6)["notes"])


def test_recover_stage1_break_even():
    r = d.recover_stage1(inputs(), p=0.5)
    assert r["best"] == "Recover Stage 1" and abs(r["dnev"] - (0.5 * 80_000 - 10_000)) < 1e-6
    assert abs(r["break_evens"]["Recovery beats expending above"] - 0.125) < 1e-9
    assert d.recover_stage1(inputs(), p=0.05)["best"] == "Expend Stage 1"


def test_buy_fuel_far_loses_near_wins():
    far = d.buy_fuel(inputs())
    assert far["best"].startswith("Buy at home") and far["sweep"] == []
    near = d.buy_fuel(inputs(ports=PORTS))
    assert "next_door" in near["best"] and near["dnev"] > 0
    assert abs(d.km(PORTS[0], PORTS[1]) - 6371 * 3.141592653589793 / 2) < 1


def test_render_is_one_screen():
    inp = inputs()
    text = d.render(d.launch_now(inp, p=0.6), inp)
    assert "VERDICT:" in text and "GUESS" in text and len(text.splitlines()) <= 30


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn(); n += 1; print("PASS", name)
    print("all %d passed" % n)
