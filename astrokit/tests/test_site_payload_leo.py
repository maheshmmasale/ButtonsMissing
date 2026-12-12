"""step_site FDIR for a LEO payload assembly (issue #107 gate 5b).

    python3 tests/test_site_payload_leo.py        (pytest also works)
"""
import os
import random
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

from astrokit import flight2d  # noqa: E402

SCRIPT = os.path.join(ROOT, "flight_sw", "site_payload_leo.py")
step = flight2d.load_vm_script(SCRIPT, entry="step_site")
FLOOR, RESERVE, TICK_H = 0.10, 0.35, 8.64

COMPUTE = dict(base_draw_kw=4.0, full_duty_draw_kw=184.0, battery_cap_kwh=2000.0)   # 180 kW cluster
SOLAR = dict(base_draw_kw=4.0, full_duty_draw_kw=16.0, battery_cap_kwh=200.0)       # 420 kW transmitter


def tel(**kw):
    t = dict(bus_temp_k=300.0, battery_kwh=1500.0, battery_cap_kwh=2000.0, battery_pct=0.75,
             solar_gen_kw=0.0, nuclear_gen_kw=0.0, base_draw_kw=4.0, full_duty_draw_kw=184.0,
             last_power_ratio=1.0, loop_a_kpa=250.0, loop_b_kpa=250.0, health=1.0,
             edac_seu_count=0, sel_latched=False, flare_active=False, cme_eta_ticks=-1.0,
             lox_ullage_kpa=0.0, lh2_ullage_kpa=0.0, lch4_ullage_kpa=0.0)
    t.update(kw)
    return t


def simulate(profile, ticks, gen_kw, dark, batt_kwh, spec, bus=300.0):
    """Battery trajectory under the policy. dark(i) -> True when the array is dark."""
    cap, base, full = spec["battery_cap_kwh"], spec["base_draw_kw"], spec["full_duty_draw_kw"]
    pct_min, duties = 1.0, []
    for i in range(ticks):
        g = 0.0 if dark(i) else gen_kw
        t = tel(battery_kwh=batt_kwh, battery_cap_kwh=cap, battery_pct=batt_kwh / cap,
                solar_gen_kw=g, bus_temp_k=bus, **{k: v for k, v in spec.items() if k != "battery_cap_kwh"})
        d = step(t, {})["duty_cycle"]
        duties.append(d)
        draw = base + d * (full - base)
        batt_kwh = min(cap, max(0.0, batt_kwh + (g - draw) * TICK_H))
        pct_min = min(pct_min, batt_kwh / cap)
    return pct_min, duties


def test_never_raises_power_never_zero_evade_always():
    assert step({}, {})["duty_cycle"] >= FLOOR and step({}, {})["evade_conjunction"] is True
    rng = random.Random(11)
    for _ in range(500):
        t = {k: v for k, v in tel().items() if rng.random() < 0.6}
        t.update(bus_temp_k=rng.uniform(150, 450), battery_kwh=rng.uniform(0, 2500),
                 solar_gen_kw=rng.uniform(0, 500), base_draw_kw=rng.uniform(0, 20),
                 full_duty_draw_kw=rng.uniform(0, 300), last_power_ratio=rng.uniform(0, 1.2))
        c = step(t, {})
        assert c["evade_conjunction"] is True and c["enabled"] is True
        assert FLOOR <= c["duty_cycle"] <= 1.0
        assert 0.0 <= c["heater_kw"] <= 150.0 and 0.0 <= c["cryocooler_kw"] <= 120.0


def test_full_duty_in_sunlight_with_surplus():
    assert step(tel(solar_gen_kw=400.0), {})["duty_cycle"] == 1.0          # 400 > 184 draw


def test_compute_station_holds_battery_reserve_through_eclipse():
    # tick-averaged generation 150 kW, but a 3-tick dark spell (lunar-night-like worst case)
    pct, duties = simulate(None, 12, 150.0, lambda i: 3 <= i < 6, 1500.0, COMPUTE)
    assert pct >= RESERVE - 0.02, pct
    assert min(duties) >= FLOOR
    assert duties[4] < duties[0]              # it shed load in the dark


def test_dark_and_low_battery_goes_to_floor_not_zero():
    c = step(tel(solar_gen_kw=0.0, battery_kwh=300.0, battery_pct=0.15), {})
    assert c["duty_cycle"] == FLOOR and c["enabled"] is True


def test_flight1_case_small_battery_gets_floor_load():
    # 60 kWh lifter-sized battery, 4 kW base draw, array dark: shed everything optional
    c = step(tel(solar_gen_kw=0.0, battery_kwh=60.0, battery_cap_kwh=100.0, battery_pct=0.6,
                 base_draw_kw=4.0, full_duty_draw_kw=60.0), {})
    assert c["duty_cycle"] < 0.3 and c["evade_conjunction"] is True


def test_dual_solar_runs_full_in_light_and_survives_dark():
    pct, duties = simulate(None, 10, 420.0, lambda i: 4 <= i < 6, 200.0, SOLAR)
    assert max(duties) == 1.0 and min(duties) >= FLOOR and pct > 0.0


def test_brownout_ratio_cuts_load():
    c = step(tel(solar_gen_kw=400.0, last_power_ratio=0.4, duty_cycle=1.0), {})
    assert c["duty_cycle"] <= FLOOR + 0.2


def test_thermal_bounds():
    hot = step(tel(solar_gen_kw=400.0, bus_temp_k=345.0), {})
    assert hot["duty_cycle"] < 0.4 and hot["coolant_loop"] == "dual"
    assert step(tel(solar_gen_kw=400.0, bus_temp_k=360.0), {})["duty_cycle"] == FLOOR
    cold = step(tel(solar_gen_kw=400.0, bus_temp_k=225.0), {})
    assert cold["heater_kw"] > 5.0 and cold["coolant_loop"] == "stowed" and cold["duty_cycle"] <= 0.5
    ok = step(tel(solar_gen_kw=400.0, bus_temp_k=300.0), {})
    assert ok["heater_kw"] == 0.0 and ok["duty_cycle"] == 1.0


def test_leak_cryo_sel_seu_flare():
    assert step(tel(loop_a_kpa=100.0), {})["coolant_loop"] == "loop_b"
    assert step(tel(loop_b_kpa=100.0), {})["coolant_loop"] == "loop_a"
    c = step(tel(lh2_ullage_kpa=280.0, solar_gen_kw=400.0), {})
    assert c["vent"] == {"lh2": 0.2} and c["cryocooler_kw"] > 0.0
    c = step(tel(sel_latched=True, solar_gen_kw=400.0), {})
    assert c["avionics_power_cycle"] is True and c["duty_cycle"] >= FLOOR
    assert step(tel(edac_seu_count=2), {})["edac_scrub"] is True
    assert step(tel(flare_active=True, solar_gen_kw=400.0), {})["duty_cycle"] == FLOOR


def test_high_heat_replay_no_bang_bang_and_peak_bounded():
    """Stand v1 failure: duty cycled 0.1 <-> 1.0 and the bus swung 300 <-> 400 K. Plant model fitted
    to that trace: next-tick bus = 290 + 100 * duty (one-tick lag), starting hot at 358 K."""
    mem, bus, peaks, duties = {}, 358.0, [], []
    for i in range(72):
        t = tel(bus_temp_k=bus, solar_gen_kw=400.0, battery_kwh=850.0, battery_cap_kwh=850.0, battery_pct=1.0)
        d = step(t, mem)["duty_cycle"]
        duties.append(d)
        bus = 290.0 + 100.0 * d
        peaks.append(bus)
    assert max(peaks[1:]) <= 350.0, max(peaks[1:])
    assert sum(1 for b in peaks if b > 395.0) == 0
    tail = duties[20:]
    assert max(tail) - min(tail) < 0.1, (min(tail), max(tail))     # settled, not cycling
    assert 0.2 < tail[-1] < 0.6                                   # revenue not thrown away


def test_lunar_night_replay_battery_never_zero_and_heater_first():
    """Stand v1 failure: 850 kWh gone in 12 ticks at duty 0.1 (87 kWh/tick), then freeze. A 63-tick
    night must be budgeted: draw = base + duty*span fits the battery to the end, heater has priority."""
    base, full, cap = 0.4, 100.0, 850.0                       # draw 10.1 kW at duty 0.1 = the stand's 87 kWh/tick
    for ttl_known in (True, False):
        mem, batt, bus, duties, heat = {}, cap, 269.0, [], []
        for i in range(72):
            night = 4 <= i < 67
            ttl = float(67 - i) if (ttl_known and night) else (-1.0 if not ttl_known else 0.0)
            t = tel(bus_temp_k=bus, solar_gen_kw=0.0 if night else 150.0, battery_kwh=batt, battery_cap_kwh=cap,
                    battery_pct=batt / cap, base_draw_kw=base, full_duty_draw_kw=full,
                    ticks_to_lighting_change=ttl)
            c = step(t, mem)
            assert c["duty_cycle"] > 0.0 and c["evade_conjunction"] is True
            duties.append(c["duty_cycle"])
            heat.append(c["heater_kw"])
            draw = base + c["duty_cycle"] * (full - base) + c["heater_kw"]
            gen = 0.0 if night else 150.0
            batt = min(cap, max(0.0, batt + (gen - draw) * TICK_H))
            bus = 245.0 if c["heater_kw"] > 0.0 else max(230.0, bus - 0.5)    # crude: heat held while heated
            if night and i > 8:
                assert batt > 0.0, (ttl_known, i, batt)
        assert batt > 0.0
        assert max(duties[10:60]) < 0.1, max(duties[10:60])         # deep night: far below the v1 duty 0.1
        assert min(duties) >= 0.005
    # heater priority: when cold in deep night the heater takes budget before the duty does
    mem = {"n_dark": 9}
    c = step(tel(bus_temp_k=225.0, solar_gen_kw=0.0, battery_kwh=400.0, battery_cap_kwh=850.0, battery_pct=0.47,
                 base_draw_kw=0.4, full_duty_draw_kw=100.0, ticks_to_lighting_change=40.0), mem)
    assert c["heater_kw"] > 0.0 and c["coolant_loop"] == "stowed" and c["duty_cycle"] >= 0.005


def test_dual_power_beaming_kit_runs_flat_out_and_keeps_floor_in_the_dark():
    """Ryan's final payload: frame + 2 solar_power_transmitters (2 x 420 kW gen, 2 x 12 kW draw)."""
    spec = dict(base_draw_kw=4.0, full_duty_draw_kw=28.0, battery_cap_kwh=200.0)
    mem, ds = {}, []
    for i in range(12):
        dark = 5 <= i < 7
        t = tel(bus_temp_k=310.0, solar_gen_kw=0.0 if dark else 840.0, battery_kwh=150.0, battery_pct=0.75,
                **spec)
        c = step(t, mem)
        ds.append(c["duty_cycle"])
        assert c["evade_conjunction"] is True
    assert ds[0] == 1.0 and min(ds) > 0.0 and min(ds[:6]) >= FLOOR   # deep-night mode may go below the floor, never 0


def _ops(t):
    fn = step.__code__.co_filename
    n = [0]

    def tr(frame, event, arg):
        if frame.f_code.co_filename != fn:
            return None
        frame.f_trace_opcodes = True
        if event == "opcode":
            n[0] += 1
        return tr
    sys.settrace(tr)
    try:
        step(t, {})
    finally:
        sys.settrace(None)
    return n[0]


def test_lint_strict_and_ops_budget():
    r = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "lint_vm.py"), "--strict",
                        SCRIPT, "step_site"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    worst = tel(bus_temp_k=400.0, sel_latched=True, flare_active=True, lox_ullage_kpa=300.0,
                lh2_ullage_kpa=300.0, lch4_ullage_kpa=300.0, loop_a_kpa=50.0, edac_seu_count=2,
                health=0.5, repair_parts_needed_t=1.0, last_power_ratio=0.2)
    assert max(_ops(worst), _ops(tel()), _ops({})) < 2400


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn(); n += 1; print("PASS", name)
    print("all %d passed" % n)
