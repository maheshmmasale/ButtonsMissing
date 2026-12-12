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
# The server's total dry mass for bp-37389 is 31.9 t (liftoff 401.9 t with 10 t
# payload and 360 t propellant); the twin's floor model gives 28.2 t. The trace
# cannot split the difference, so it goes on S1 (the heavy, 9-engine stage).
SERVER_DRY_EXTRA_T = 3.7


def vehicle(extra_s1_dry=SERVER_DRY_EXTRA_T):
    veh = flight2d.build_vehicle(copy.deepcopy(VEHICLE["stages"]),
                                 VEHICLE["fairing"], VEHICLE["payload_mass_t"])
    veh["stages"][0]["dry_mass_t"] += extra_s1_dry
    return veh


def test_server_dry_mass_matches_the_run():
    assert abs(flight2d.liftoff_mass_t(vehicle()) - 401.9) < 0.05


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
    assert all(t["max_thrust_kn"] > 0.0 and t["isp_eff_s"] > 0.0 for t in wet)
    assert r["outcome"] == "orbit", r


def test_nominal_ascent_reaches_orbit_with_server_dry_mass():
    r = flight2d.fly_ascent(flight2d.load_vm_script(SCRIPT), vehicle(), **PAD)
    assert r["outcome"] == "orbit" and r["error"] is None, r
    assert 3.0e5 < r["periapsis_m"] and r["ecc"] < 0.02
    assert r["peak_q_pa"] < 52000.0 and r["peak_g"] < 11.5


def test_dispersions_at_the_equatorial_pad_all_reach_orbit():
    n_ok, res = flight2d.sweep(flight2d.load_vm_script(SCRIPT), vehicle(),
                               flight2d.dispersion_cases(24), **PAD)
    assert n_ok == 24, [x["outcome"] for x in res]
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
            if f <= 0.0 or isp <= 0.0 or mass <= 0.0:
                assert "active_engines" not in out


def test_without_a_held_pitch_it_falls_back_to_prograde_safely():
    step = flight2d.load_vm_script(SCRIPT)
    telem, _ = _sep_telemetry()
    out = step(telem, {})                     # fresh mem: nothing held yet
    assert out["stage_sep"] is True and -90.0 <= out["pitch_deg"] <= 90.0


def test_lint_strict_and_vm_budget():
    lint = subprocess.run([sys.executable, "-I",
                           os.path.join(ROOT, "tools", "lint_vm.py"),
                           "--strict", SCRIPT], capture_output=True, text=True)
    assert lint.returncode == 0, lint.stdout + lint.stderr
    r = flight2d.fly_ascent(flight2d.load_vm_script(SCRIPT), vehicle(),
                            count_ops=False, **PAD)
    assert len(repr(r["max_mem_bytes"])) and r["max_mem_bytes"] < 1024


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn(); n += 1; print("PASS", name)
    print("all %d passed" % n)
