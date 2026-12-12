"""Offline tests for economy.launch_decision. Run: python3 tests/test_launch_decision.py  (from economy/), or pytest."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from economy import launch_decision as ld  # noqa: E402
from economy.launch_inputs import Inp, MISSING  # noqa: E402

NOW = time.mktime((2026, 12, 12, 12, 0, 0, 0, 0, -1))     # noon: 3 hours before the 3 PM deadline
CFG = dict(rev_per_tick=2000.0, fuel_cost=0.0)            # fixed, so tests do not depend on data/catalog.json


def inputs(**over):
    T = 1000
    g = {"_notes": [], "tick_now": Inp(T, "t", T), "seconds_per_tick": Inp(2.5, "t"),
         "cash_usd": Inp(3_900_000.0, "t", T), "debt_usd": Inp(0.0, "t", T), "rocket_present": Inp(True, "t", T),
         "fuel_total_t": Inp(522.0, "t", T), "software_bound": Inp(True, "t"), "software_uploaded": Inp(True, "t"),
         "qualification_runs_passed": Inp(2, "t"), "min_azimuth_deg": Inp(0.0, "t"), "max_azimuth_deg": Inp(180.0, "t"),
         "clearance": Inp("clear", "t", T), "lightning_risk": Inp(0.0, "t", T), "wind_shear_ms": Inp(7.0, "t", T),
         "cloud_cover": Inp(0.1, "t", T), "next_clear_eta_ticks": Inp(0, "t", T),
         "fleet_value_usd": Inp(159_271.0, "t", T), "receipts": Inp([], "t")}
    g.update(over)
    return g


def run(g=None, **cfg):
    return ld.decide(g or inputs(), ld.Config(**{**CFG, **cfg}), now=NOW)


def test_all_clear_is_go():
    r = run()
    assert r["verdict"] == "GO" and not r["warn"], r


def test_bad_weather_waits_with_eta():
    r = run(inputs(wind_shear_ms=Inp(35.0, "t", 1000), next_clear_eta_ticks=Inp(40, "t", 1000)))
    assert r["verdict"] == "WAIT" and any("wind_shear_ms" in s for s in r["soft"])
    assert "tick 1040" in r["window"] and "12:01:40" in r["window"]        # 40 ticks x 2.5 s after noon


def test_scrub_is_no_go():
    r = run(inputs(clearance=Inp("scrub", "t", 1000), next_clear_eta_ticks=Inp(12, "t", 1000)))
    assert r["verdict"] == "NO-GO" and "tick 1012" in r["window"]


def test_missing_fuel_is_no_go():
    r = run(inputs(fuel_total_t=Inp(0.0, "t", 1000)))
    assert r["verdict"] == "NO-GO" and any("fuel loaded" in h for h in r["hard"])


def test_unknown_software_is_no_go_until_manual_flag():
    g = inputs(software_bound=MISSING("no receipt"))
    r = run(g)
    assert r["verdict"] == "NO-GO" and any("MISSING software_bound" in w for w in r["warn"])
    assert run(g, software_bound=True)["verdict"] == "GO"


def test_low_p_gives_negative_ev():
    r = run(p=0.01)
    assert r["d_nev"] < 0 and r["verdict"] == "NO-GO" and r["breakeven"] > 0.01
    no_payload = run(rev_per_tick=0.0, p=0.9)             # a flight with no revenue payload never pays back
    assert no_payload["d_nev"] < 0 and not no_payload["flips"]
    marginal = run(rev_per_tick=100.0)                    # small payload: sign changes across P = 0.3 .. 0.9
    assert marginal["flips"], marginal["grid"]


def test_stale_data_warns_and_blocks():
    r = run(inputs(clearance=Inp("clear", "t", 970)))     # 30 ticks old
    assert any(w.startswith("STALE clearance") for w in r["warn"]) and r["verdict"] == "NO-GO"


def test_value_at_risk_never_silently_zero():
    old = run(inputs(fleet_value_usd=Inp(159_271.0, "t", 900, max_age_ticks=60)))      # 100 ticks old: stale, still used
    assert old["terms"]["value_lost_if_failure"] > 150_000 and any("STALE fleet_value_usd" in w for w in old["warn"])
    fresh_enough = run(inputs(fleet_value_usd=Inp(159_271.0, "t", 975, max_age_ticks=60)))   # 25 ticks: normal for a 60 s poll
    assert not fresh_enough["warn"] and fresh_enough["verdict"] == "GO"
    gone = run(inputs(fleet_value_usd=MISSING("no leaderboard row")))
    assert gone["verdict"] == "NO-GO" and any("value at risk is unknown" in h for h in gone["hard"])


def test_cash_floor_and_azimuth():
    assert run(floor=3_800_000)["verdict"] == "NO-GO"
    assert run(azimuth=200.0)["verdict"] == "NO-GO"


def test_ev_formula():
    assert ld.ev(0.5, 200.0, 100.0, 50.0, 1000.0) == 0.5 * 200 - 0.5 * 100 - 50 + 0.5 * 1000


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn(); n += 1; print("PASS", name)
    print("all %d passed" % n)
