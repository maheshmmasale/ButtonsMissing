"""HITL #5 regression: the ascent script must survive the dry-stage telemetry.

The first $2,000 ascent run (bp-37389, az 87.5, earth_pacific_sea_alpha) died at
T+133.0 s with ZeroDivisionError: on the stage_sep step the server still reports
the empty S1 with max_thrust_kn = 0. The twin used to keep reporting F_max, so
it never saw this.

    python3 tests/test_ascent_dry_stage.py        (pytest also works)
"""
import copy
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "examples"))

from astrokit import flight2d  # noqa: E402
from ascent2d_demo import VEHICLE  # noqa: E402

SCRIPT = os.path.join(ROOT, "flight_sw", "ascent.py")
# Equatorial home pad, as flown: lat 0.05, az 87.5, elevation 22 m, live shear 7.12
PAD = dict(lat_deg=0.05, az_deg=87.5, target_alt_m=400000.0, elevation_m=22.0,
           live_wind_shear_ms=7.12)
# bp-37389 on the server: liftoff 401.9 t (10 t payload + 360 t propellant, so
# 31.9 t dry incl. the fairing); the twin's floor model gives 28.2 t. HITL run 2
# splits it: mass 78.02 t at T+135 s, 2 s after separation at 0.2376 t/s, is
# 78.5 t at separation = 70 t (60 prop + 10 payload) + S2 dry 8.5 t. The rest is
# S1 = 31.9 - 1.885 (fairing) - 8.5 = 21.5 t (the twin's 21.93 t).
SERVER_S2_DRY_T = 8.5
SERVER_TOTAL_DRY_T = 31.9


def vehicle(s2_dry=SERVER_S2_DRY_T):
    veh = flight2d.build_vehicle(copy.deepcopy(VEHICLE["stages"]),
                                 VEHICLE["fairing"], VEHICLE["payload_mass_t"])
    veh["stages"][1]["dry_mass_t"] = s2_dry
    veh["stages"][0]["dry_mass_t"] = (SERVER_TOTAL_DRY_T - s2_dry
                                      - veh["fairing"]["mass_t"])
    return veh


def test_server_dry_mass_matches_the_run():
    assert abs(flight2d.liftoff_mass_t(vehicle()) - 401.9) < 0.05
    veh = vehicle()
    assert abs(veh["stages"][1]["dry_mass_t"] + 70.0 - 78.5) < 0.01


def test_twin_reports_zero_thrust_and_isp_on_a_dry_stage():
    step = flight2d.load_vm_script(SCRIPT)
    dry, wet = [], []

    def spy(telem, mem):
        (dry if telem["stage_fuel_t"] <= 0.0 else wet).append(dict(telem))
        return step(telem, mem)

    r = flight2d.fly_ascent(spy, vehicle(), **PAD)
    assert dry, "the twin never presented a dry stage"
    for t in dry:
        assert t["max_thrust_kn"] == 0.0 and t["single_engine_thrust_kn"] == 0.0
        assert t["isp_eff_s"] == 0.0
    # stage 1 reports live thrust; later stages report 0 for the whole burn
    # (the twin's pessimistic default, HITL #5 run 2)
    assert all(t["max_thrust_kn"] > 0.0 and t["isp_eff_s"] > 0.0
               for t in wet if t["stage_idx"] == 0)
    assert all(t["max_thrust_kn"] == 0.0 and t["isp_eff_s"] == 0.0
               for t in wet if t["stage_idx"] == 1)
    assert any(t["stage_idx"] == 1 for t in wet)
    assert r["outcome"] == "orbit", r


def test_nominal_ascent_reaches_orbit_with_server_dry_mass():
    r = flight2d.fly_ascent(flight2d.load_vm_script(SCRIPT), vehicle(), **PAD)
    assert r["outcome"] == "orbit" and r["error"] is None, r
    assert 2.0e5 < r["periapsis_m"] and r["ecc"] < 0.05
    assert r["peak_q_pa"] < 52000.0 and r["peak_g"] < 11.5


def test_dispersions_at_the_equatorial_pad_all_reach_orbit():
    for tgt in (220e3, 400e3):
        n_ok, res = flight2d.sweep(flight2d.load_vm_script(SCRIPT), vehicle(),
                                   flight2d.dispersion_cases(24),
                                   **dict(PAD, target_alt_m=tgt))
        assert n_ok == 24, (tgt, [x["outcome"] for x in res])
        assert not [x for x in res if x["error"]]


def _sep_telemetry():
    """The telem dict the script sees on the stage-separation step, and the
    mem it has built up by then."""
    step = flight2d.load_vm_script(SCRIPT)
    seen = {}

    def spy(telem, mem):
        out = step(telem, mem)
        if out.get("stage_sep") and "telem" not in seen:
            seen["telem"], seen["mem"] = dict(telem), dict(mem)
        return out

    flight2d.fly_ascent(spy, vehicle(), **PAD)
    return seen["telem"], seen["mem"]


def test_step_on_zero_thrust_telemetry_does_not_divide_by_zero():
    step = flight2d.load_vm_script(SCRIPT)
    telem, mem = _sep_telemetry()
    assert telem["max_thrust_kn"] == 0.0
    # the sep step: pitch held, throttle 1.0, no active_engines key
    mem2 = {k: v for k, v in mem.items() if k != "seps"}
    mem2["seps"] = 0
    held = mem["pitch"]
    out = step(telem, mem2)
    assert out["stage_sep"] is True and out["throttle"] == 1.0
    assert "active_engines" not in out
    assert out["pitch_deg"] == held
    # every combination of dead thrust data, on and off the sep step
    for f, isp, mass in ((0.0, 5000.0, 100.0), (5000.0, 0.0, 100.0),
                         (0.0, 0.0, 100.0), (5000.0, 350.0, 0.0),
                         (-1.0, 350.0, 100.0)):
        for fuel in (0.0, 30.0):
            t = dict(telem, max_thrust_kn=f, isp_eff_s=isp, mass_t=mass,
                     stage_fuel_t=fuel)
            m = dict(mem, seps=1)             # already on the last stage
            out = step(t, m)                  # must not raise
            assert out["throttle"] > 0.0 or out["throttle"] == 0.0
            assert out["pitch_deg"] == out["pitch_deg"]          # not NaN
            # not the sep step: engines stay commanded whatever the keys say
            assert out.get("active_engines", 1) >= 1


def test_without_a_held_pitch_it_falls_back_to_prograde_safely():
    step = flight2d.load_vm_script(SCRIPT)
    telem, _ = _sep_telemetry()
    out = step(telem, {})                     # fresh mem: nothing held yet
    assert out["stage_sep"] is True and -90.0 <= out["pitch_deg"] <= 90.0


OLD_SCRIPT = os.path.join(HERE, "data", "ascent_frozen_pitch_v2.py")


def _s2_rows(script, **kw):
    r = flight2d.fly_ascent(flight2d.load_vm_script(script), vehicle(),
                            record_every=20, **dict(PAD, **kw))
    return r, [h for h in r["history"] if h["stage_idx"] == 1]


# HITL run 2 (diagnosis): the pitch was pinned at PITCH_MIN (-35) on every S2 row
# because the server's target_alt_m is ~220 km (telemetry has no target echo, but
# the twin at 220 km reproduces the run to ~3%: -1736 x 1574 km vs the server's
# -1692 x 1535 km, fuel_exhausted at 385.5 s, S2 pitch -35 throughout), not
# because the thrust keys were zero. The 400 km-tuned S1 (5 deg bend) left the
# stack too high for S2 to cancel the climb inside PITCH_MIN.
RUN2 = {"apoapsis_m": 1534.5e3, "periapsis_m": -1691.8e3, "t": 385.5}


def test_regression_run2_is_reproduced_and_fixed():
    r, rows = _s2_rows(OLD_SCRIPT, target_alt_m=220e3, zero_upper_stage_telem=False)
    assert rows and all(h["pitch_deg"] == -35.0 for h in rows), \
        sorted(set(h["pitch_deg"] for h in rows))
    assert r["outcome"] == "fuel_exhausted" and r["t"] == RUN2["t"], (r["outcome"], r["t"])
    assert abs(r["apoapsis_m"] - RUN2["apoapsis_m"]) < 0.1 * RUN2["apoapsis_m"]
    assert abs(r["periapsis_m"] - RUN2["periapsis_m"]) < 0.1 * abs(RUN2["periapsis_m"])
    # the same flight with the fixed script: steered S2, orbit at 220 km
    for zero in (True, False):
        r3, rows3 = _s2_rows(SCRIPT, target_alt_m=220e3, zero_upper_stage_telem=zero)
        assert r3["outcome"] == "orbit" and r3["error"] is None, (zero, r3["outcome"])
        assert 145e3 < r3["periapsis_m"] and r3["apoapsis_m"] < 4 * 220e3
        pitches = [h["pitch_deg"] for h in rows3]
        assert max(pitches) - min(pitches) > 10.0, pitches


def _fly_with_target(script, target_fn, **kw):
    step = flight2d.load_vm_script(script)

    def spy(telem, mem):
        return step(dict(telem, target_alt_m=target_fn(telem["t"])), mem)

    return flight2d.fly_ascent(spy, vehicle(), **dict(PAD, **kw))


V3_SCRIPT = os.path.join(HERE, "data", "ascent_target_dependent_v3.py")


def test_guidance_ignores_the_servers_target_alt_m():
    """HITL runs 2 and 3: the S2 pitch swung between its limits as if
    target_alt_m changed. The script must orbit whatever the key says,
    including a value that jumps mid-flight."""
    for tgt in (0.0, 150e3, 220e3, 400e3, 800e3):
        r = _fly_with_target(SCRIPT, lambda t, tgt=tgt: tgt)
        assert r["outcome"] == "orbit", (tgt, r["outcome"])
        assert 145e3 + 15e3 < r["periapsis_m"] and r["apoapsis_m"] < 4 * max(tgt, 145e3), (tgt, r)
    for flip in (100.0, 150.0, 185.0, 250.0):
        r = _fly_with_target(SCRIPT, lambda t, f=flip: 400e3 if t < f else 220e3)
        assert r["outcome"] == "orbit", (flip, r["outcome"])
    # the previous (target-dependent) script is NOT immune: it fails when the
    # key flips mid-burn, which is the run-3 failure mode
    bad = _fly_with_target(V3_SCRIPT, lambda t: 400e3 if t < 150.0 else 220e3,
                           zero_upper_stage_telem=False)
    assert bad["outcome"] != "orbit", bad["outcome"]


def test_other_vehicle_needs_its_own_schedule_which_the_generator_makes():
    """A hydrolox upper stage flown with the bp-37389 table is not guaranteed;
    tools/gen_s2_schedule.py makes the right table and the result orbits."""
    sys.path.insert(0, os.path.join(ROOT, "tools"))
    import gen_s2_schedule as gen
    st = copy.deepcopy(VEHICLE["stages"])
    st[1].update(propellant="hydrolox", propellant_mass_t=45.0,
                 engine_count=1, thrust_per_engine_kn=900.0)
    veh = flight2d.build_vehicle(st, VEHICLE["fairing"], 10.0)
    veh["stages"][1]["dry_mass_t"] += 3.5
    ts, ps, vs, ref = gen.generate(veh, **dict(PAD, target_alt_m=280e3))
    assert ref["outcome"] == "orbit" and ts[0] == 0.0 and len(ts) == len(ps) >= 10
    src = gen.render_script(open(SCRIPT).read(), ts, ps, vs)
    n_ok, res = flight2d.sweep(flight2d.load_vm_script(src), veh,
                               flight2d.dispersion_cases(12), **dict(PAD, target_alt_m=400e3))
    assert n_ok == 12, [x["outcome"] for x in res]
    # the rendered script is still a valid VM script
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False) as fh:
        fh.write(src)
    lint = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "lint_vm.py"),
                           "--strict", fh.name], capture_output=True, text=True)
    os.unlink(fh.name)
    assert lint.returncode == 0, lint.stdout


def test_guidance_does_not_need_thrust_keys_or_isp():
    """Orbit with the S2 keys zero (default) or live; the result must not
    depend on them."""
    base = flight2d.fly_ascent(flight2d.load_vm_script(SCRIPT), vehicle(), **PAD)
    live = flight2d.fly_ascent(flight2d.load_vm_script(SCRIPT), vehicle(),
                               zero_upper_stage_telem=False, **PAD)
    assert base["outcome"] == live["outcome"] == "orbit"
    assert abs(base["periapsis_m"] - live["periapsis_m"]) < 25000.0
    assert abs(base["apoapsis_m"] - live["apoapsis_m"]) < 25000.0


def test_lint_strict_and_vm_budget():
    lint = subprocess.run([sys.executable, "-I",
                           os.path.join(ROOT, "tools", "lint_vm.py"),
                           "--strict", SCRIPT], capture_output=True, text=True)
    assert lint.returncode == 0, lint.stdout + lint.stderr
    r = flight2d.fly_ascent(flight2d.load_vm_script(SCRIPT), vehicle(),
                            count_ops=False, **PAD)
    assert r["max_mem_bytes"] < 1024


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn(); n += 1; print("PASS", name)
    print("all %d passed" % n)
