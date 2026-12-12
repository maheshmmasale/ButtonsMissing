"""Offline tests for economy.launch_decision. Run: python3 tests/test_launch_decision.py  (from economy/), or pytest."""
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from economy import launch_decision as ld  # noqa: E402
from economy.launch_inputs import Inp, MISSING  # noqa: E402

NOW = time.mktime((2026, 12, 12, 12, 0, 0, 0, 0, -1))     # wall clock only dates the weather window; earnings run to match end by tick
CFG = dict(rev_per_tick=2000.0, fuel_cost=0.0, payload_build=250_000.0, site_qualified=True, payload_aboard=True)            # fixed, so tests do not depend on data/catalog.json


def inputs(**over):
    T = 1000
    g = {"_notes": [], "tick_now": Inp(T, "t", T), "seconds_per_tick": Inp(2.5, "t"),
         "cash_usd": Inp(3_900_000.0, "t", T), "debt_usd": Inp(0.0, "t", T), "rocket_present": Inp(True, "t", T),
         "fuel_total_t": Inp(522.0, "t", T), "software_bound": Inp(True, "t"), "software_uploaded": Inp(True, "t"), "site_autonomy_bound": Inp(True, "t"),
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


def test_no_launch_without_survival_program():
    unbound = run(inputs(site_autonomy_bound=MISSING("no receipt")))
    assert unbound["verdict"] == "NO-GO" and any("survival program (step_site) bound" in h for h in unbound["hard"])
    assert run(inputs(site_autonomy_bound=MISSING("no receipt")), site_bound=True)["verdict"] == "GO"
    unqualified = run(site_qualified=False)
    assert unqualified["verdict"] == "NO-GO" and any("autonomy stand" in h for h in unqualified["hard"])


def test_old_binds_do_not_clear_a_replacement_rocket(tmp_path=None):
    import json, tempfile, pathlib
    from economy import launch_inputs as li
    d = pathlib.Path(tmp_path or tempfile.mkdtemp())
    rocket = {"assembly_id": li.ROCKET, "node_id": "earth_pad", "in_transit": False, "fuel_t": 0.0, "health": 1.0}
    def pkt(tick, kind, data):
        return json.dumps({"recv_ts": 1000.0 + tick * 2.5, "packet": {"seq": tick, "tick": tick, "kind": kind, "data": data}})
    def pulse(tick, present):
        return pkt(tick, "telemetry_pulse", {"tick": tick, "cash": 1.0, "credit_debt": 0.0, "home_weather": {}, "assemblies": [rocket] if present else []})
    def bind(tick, what):
        return pkt(tick, "action_receipt", {"ok": True, "tick": tick, "summary": f"bound {what} 'x' (id) to {li.ROCKET}"})
    lines = [pulse(1, True), bind(2, "Ascent GNC"), bind(3, "Edge Site Autonomy"), pulse(4, True), pulse(5, False), pulse(6, True)]
    old, li.DATA = li.DATA, d
    try:
        (d / "stream.jsonl").write_text("\n".join(lines) + "\n")
        g = li.gather(now=1000.0 + 6 * 2.5)
        assert g["software_bound"].missing and g["site_autonomy_bound"].missing, "binds from before the loss must not count"
        (d / "stream.jsonl").write_text("\n".join(lines + [bind(7, "Edge Site Autonomy"), pulse(8, True)]) + "\n")
        g = li.gather(now=1000.0 + 8 * 2.5)
        assert g["site_autonomy_bound"].value is True and g["software_bound"].missing, "a site bind is not an ascent bind"
    finally:
        li.DATA = old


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


def test_rocket_and_fuel_not_double_counted():
    # the launch cost is all-in: neither the rocket's fleet value nor the fuel bill may be added on top
    base = run(p=0.0)
    assert base["d_nev"] == -ld.Config().cost - 250_000 + 250_000 * 0.8 * 0.05    # lose launch + payload, keep the wreck residual
    assert run(inputs(fleet_value_usd=Inp(10_000_000.0, "t", 1000)), p=0.0)["d_nev"] == base["d_nev"]
    assert run(inputs(fleet_value_usd=MISSING("rocket lost")), p=0.0)["d_nev"] == base["d_nev"]
    assert run(fuel_cost=500_000.0, p=0.0)["d_nev"] == base["d_nev"]


def test_no_launch_without_payload_and_default_azimuth():
    r = run(payload_aboard=False)
    assert r["verdict"] == "NO-GO" and any("payload" in h for h in r["hard"])
    assert ld.Config().azimuth == 87.5 and ld.Config().payload_aboard is False


def test_cash_floor_and_azimuth():
    assert run(floor=3_800_000)["verdict"] == "NO-GO"
    assert run(azimuth=200.0)["verdict"] == "NO-GO"


def test_earnings_run_to_match_end_not_3pm():
    # tick 1000 with 5 ticks to first revenue: 9,075 earning ticks whatever the wall clock says (issue 92)
    late = ld.decide(inputs(), ld.Config(**CFG), now=NOW + 6 * 3600)
    assert run()["terms"]["earning_ticks"] == late["terms"]["earning_ticks"] == 10_080 - 1000 - 5


def test_default_launch_cost_is_the_measured_receipts():
    assert ld.Config().cost == 248_861 + 132_878          # tick 1904 lifter rebuild + ticks 1616-1618 fuel load


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn(); n += 1; print("PASS", name)
    print("all %d passed" % n)
