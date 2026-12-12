"""Tests for astrokit.landing2d (booster_landing / powered_descent twin) and
the flight_sw/booster_landing.py and flight_sw/powered_descent.py templates.

    python3 tests/test_landing.py        (pytest also works)
"""
import math
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from astrokit import flight2d as f2  # noqa: E402
from astrokit import landing2d as L  # noqa: E402
from astrokit.rocket import validate_stage  # noqa: E402
import lint_vm  # noqa: E402

BOOSTER_SW = os.path.join(ROOT, "flight_sw", "booster_landing.py")
DESCENT_SW = os.path.join(ROOT, "flight_sw", "powered_descent.py")

# The demo launcher's Stage 1 (examples/ascent2d_demo.py), made reusable.
S1 = {"name": "S1", "propellant": "methalox", "propellant_mass_t": 300.0,
      "engine_count": 9, "thrust_per_engine_kn": 900.0,
      "nozzle_expansion_ratio": 16.0, "reusable": True, "dry_mass_t": 0.0}
# A small lander: 6 x 15 kN methalox, 8 t tanks, 2 t payload.
LANDER = {"name": "LM", "propellant": "methalox", "propellant_mass_t": 8.0,
          "engine_count": 6, "thrust_per_engine_kn": 15.0,
          "nozzle_expansion_ratio": 60.0}


def close(a, b, tol):
    return abs(a - b) <= tol * max(1.0, abs(b))


def _src(path, **repl):
    """Template source with top-level tunables replaced."""
    lines = open(path).read().split("\n")
    for k, v in repl.items():
        for i, ln in enumerate(lines):
            if ln.startswith(k + " = "):
                lines[i] = "%s = %r" % (k, v)
                break
        else:
            raise KeyError(k)
    return "\n".join(lines)


def _coast(telem, mem):
    return {"throttle": 0.0, "pitch_deg": 90.0}


def _first_telem(fly, *args, **kw):
    seen = []

    def probe(telem, mem):
        seen.append(dict(telem))
        return {"throttle": 0.0}
    fly(probe, *args, max_time_s=0.5, **kw)
    return seen[0]


# ---------------------------------------------------------------- formulas

def test_booster_drag_and_heating_formulas():
    assert L.booster_area_m2(0.0) == 7.0                 # clamp low
    assert close(L.booster_area_m2(100.0), 11.0, 1e-12)
    assert close(L.booster_area_m2(300.0), 20.0, 1e-12)
    assert L.booster_area_m2(650.0) == 28.0              # clamp high
    assert close(L.booster_area_m2(476.0), 27.92, 1e-12)
    # q_dot = k_SG * sqrt(rho / 2) * v^3
    assert close(L.booster_heat_wm2(0.02, 1000.0, 1.7415e-4), 17415.0, 1e-9)
    assert L.booster_heat_wm2(0.0, 2000.0, 1.7415e-4) == 0.0
    # the twin's drag: D = 0.5 rho v^2 * 1.15 * A_ref, along -v_air, no wind
    s = validate_stage(S1, 0)
    b = L.body_params("earth")
    c = L._Craft("booster_landing", s, 30.0, 0.0, b, 0.0, 90.0, L.BOOSTER_CD,
                 L.booster_area_m2(300.0), 1.0, 1.0, 1.0, 0.0, 0.0)
    r = c.R + 10000.0
    vt = c.v_rot * r / c.R                  # pure vertical fall in the air
    y = [r, 0.0, -300.0, vt, c.mass_kg()]
    d = c.deriv(y, {"throttle": 0.0, "pitch_deg": 90.0, "active_engines": 9},
                1.0)
    rho = f2.atmosphere(10000.0)[0]
    drag = 0.5 * rho * 300.0 ** 2 * 1.15 * 20.0 / c.mass_kg()
    grav = -c.mu / r ** 2 + vt * vt / r
    assert close(d[2], grav + drag, 1e-9), (d[2], grav + drag)
    assert c.info(y, {"throttle": 0.0, "pitch_deg": 90.0,
                      "active_engines": 9})["wind"] == 0.0


def test_descent_limits_and_divert_model():
    assert L.descent_touchdown_limit_ms(1.625, 2376.0) == 7.5
    assert L.descent_touchdown_limit_ms(0.124, 166.0) == 7.5   # psyche
    assert L.descent_touchdown_limit_ms(0.0057, 11.25) == 4.5  # phobos
    assert close(L.descent_touchdown_limit_ms(0.001, 5.0), 2.25, 1e-12)
    assert L.descent_touchdown_limit_ms(0.0001, 1.0) == 1.2
    assert L.effective_slope_deg(35.0, 0.0) == 35.0
    assert close(L.effective_slope_deg(35.0, 200.0), 25.0, 1e-12)
    assert L.effective_slope_deg(10.0, 1000.0) == 0.0
    b = L.body_params("phobos")
    assert b["g0"] < L.MICROGRAVITY_G0
    assert close(b["mu_m3"], 0.0057 * 11100.0 ** 2, 1e-9)


def test_default_states():
    st = L.default_descent_state("moon")
    assert st["alt_m"] == 15000.0 and st["v_radial_ms"] == 0.0
    assert abs(st["v_tangential_ms"] - 1692.7) < 0.5, st
    assert L.default_descent_state("mars")["alt_m"] == 12000.0
    assert L.default_descent_state("phobos")["alt_m"] == 2000.0
    t = _first_telem(L.fly_booster_landing, S1, 30.0, lat_deg=28.57,
                     az_deg=90.0)
    v_rot = 465.1 * math.cos(math.radians(28.57))
    assert close(t["alt_m"], 62000.0, 1e-9)
    assert close(t["downrange_m"], 95000.0, 1e-9)
    assert t["v_radial_ms"] == 380.0
    assert close(t["v_tangential_ms"], v_rot + 1550.0, 1e-12)
    assert close(t["pad_error_m"], 300000.0 - 95000.0, 1e-9)   # ASDS default
    t = _first_telem(L.fly_booster_landing, S1, 30.0, pad="rtls")
    assert close(t["pad_error_m"], 95000.0, 1e-9)


def test_telem_keys():
    for t in (_first_telem(L.fly_booster_landing, S1, 30.0),
              _first_telem(L.fly_powered_descent, LANDER, 8.0, body="moon",
                           terrain_slope_deg=12.0)):
        for k in ("phase", "body_id", "t", "alt_m", "r_m", "body_radius_m",
                  "body_mu_m3_s2", "body_g_ms2", "gravity_ms2", "local_g_ms2",
                  "rot_vel_ms", "escape_vel_ms", "downrange_m", "pad_error_m",
                  "v_radial_ms", "v_tangential_ms", "v_rel_tangential_ms",
                  "v_surface_ms", "v_air_ms", "speed_ms", "mach",
                  "dyn_pressure_pa", "max_q_limit_pa", "g_load", "mass_t",
                  "stage_fuel_t", "engine_count", "single_engine_thrust_kn",
                  "min_throttle", "max_thrust_kn", "isp_eff_s",
                  "max_touchdown_speed_ms", "terrain_slope_deg",
                  "boulder_hazard", "anchor_required_above_ms",
                  "anchor_grapple_armed"):
            assert k in t, k
        for k in L.FORBIDDEN_TELEM:
            assert k not in t, k
        assert t["speed_ms"] == t["v_surface_ms"]      # surface-relative
    tb = _first_telem(L.fly_booster_landing, S1, 30.0)
    assert tb["phase"] == "booster_landing"
    assert tb["max_touchdown_speed_ms"] == 3.5
    assert tb["max_q_limit_pa"] == 72000.0
    td = _first_telem(L.fly_powered_descent, LANDER, 8.0, body="moon",
                      terrain_slope_deg=12.0)
    assert td["phase"] == "powered_descent"
    assert td["terrain_slope_deg"] == 12.0
    assert td["max_touchdown_speed_ms"] == 7.5


def test_pitch_convention_and_default_pitch():
    # vacuum (Moon), one step from a hover-ish state
    st = {"alt_m": 5000.0, "downrange_m": 0.0, "v_radial_ms": 0.0,
          "v_t_over_rot_ms": 100.0}

    def run(cmd):
        r = L.fly_powered_descent(lambda t, m: dict(cmd), LANDER, 8.0,
                                  body="moon", state=st, max_time_s=1.0,
                                  record_every=1)
        return r["history"][0], r["history"][-1]

    _, retro = run({"throttle": 1.0, "pitch_deg": 180.0})
    _, prog = run({"throttle": 1.0, "pitch_deg": 0.0})
    _, retro2 = run({"throttle": 1.0, "pitch_deg": -180.0})
    _, omitted = run({"throttle": 1.0})
    _, up = run({"throttle": 1.0, "pitch_deg": 90.0})
    assert retro["v_rel_tangential_ms"] < 99.0 < 101.0 \
        < prog["v_rel_tangential_ms"]
    assert close(retro["v_rel_tangential_ms"],
                 retro2["v_rel_tangential_ms"], 1e-9)
    # omitted pitch = +90 radial up, NOT retrograde
    assert omitted["v_radial_ms"] > 0.5
    assert close(omitted["v_radial_ms"], up["v_radial_ms"], 1e-12)
    assert abs(omitted["v_rel_tangential_ms"] - 100.0) < 0.1


def test_command_validation_and_inputs():
    r = L.fly_booster_landing(lambda t, m: {"throttle": 1.0,
                                            "pitch_deg": 181.0}, S1, 30.0)
    assert r["outcome"] == "script_error" and "pitch" in r["error"]
    r = L.fly_booster_landing(lambda t, m: {"throttle": 0.2,
                                            "pitch_deg": 180.0,
                                            "active_engines": 1},
                              S1, 30.0, max_time_s=2.0)
    assert r["warnings"] and "floor" in r["warnings"][0]
    r = L.fly_powered_descent(lambda t, m: {"throttle": 0.0,
                                            "divert_cmd_ms": 13.0},
                              LANDER, 8.0)
    assert r["outcome"] == "script_error" and "divert" in r["error"]
    r = L.fly_booster_landing(lambda t, m: {"throttle": 1.0,
                                            "active_engines": 10}, S1, 30.0)
    assert r["outcome"] == "script_error"
    r = L.fly_booster_landing("def step(telem, mem):\n    return 1 / 0\n",
                              S1, 30.0)
    assert r["outcome"] == "script_error" and "ZeroDivision" in r["error"]
    for bad in (dict(stage_spec=dict(S1, reusable=False), fuel_t=30.0),
                dict(stage_spec=S1, fuel_t=0.05),
                dict(stage_spec=S1, fuel_t=400.0),
                dict(stage_spec=S1, fuel_t=30.0,
                     droneship_downrange_m=10000.0),
                dict(stage_spec=S1, fuel_t=30.0, pad="lz1")):
        try:
            L.fly_booster_landing(_coast, **bad)
        except ValueError:
            continue
        raise AssertionError("accepted %r" % (bad,))


# ---------------------------------------------------------------- outcomes

def test_booster_envelope_and_touchdown_outcomes():
    # ballistic from the stand start: Max-Q RUD on entry
    r = L.fly_booster_landing(_coast, S1, 30.0)
    assert r["outcome"] == "rud_max_q" and r["peak_q_pa"] > 72000.0
    # all 9 engines on a light booster: > 14.5 g
    r = L.fly_booster_landing(lambda t, m: {"throttle": 1.0,
                                            "pitch_deg": 180.0}, S1, 30.0)
    assert r["outcome"] == "rud_g_load" and r["peak_g"] > 14.5, r["peak_g"]
    low = {"alt_m": 2000.0, "downrange_m": 300000.0, "v_radial_ms": -50.0,
           "v_t_over_rot_ms": 0.0}
    r = L.fly_booster_landing(_coast, S1, 30.0, state=low)
    assert r["outcome"] == "hard_landing" and r["touchdown_speed_ms"] > 3.5
    r = L.fly_booster_landing(lambda t, m: {"throttle": 0.32, "pitch_deg": 90,
                                            "active_engines": 1},
                              S1, 0.2, state=low)
    assert r["outcome"] == "fuel_exhausted_crash" and r["fuel_left_t"] == 0.0
    # drop test in vacuum: touchdown speed interpolated to alt = 0
    drop = {"alt_m": 100.0, "downrange_m": 300000.0, "v_radial_ms": 0.0,
            "v_t_over_rot_ms": 0.0}
    r = L.fly_booster_landing(_coast, S1, 30.0, state=drop, body="moon",
                              az_deg=0.0)
    v = math.sqrt(2.0 * 1.625 * 100.0)
    assert abs(r["touchdown_interp_ms"] - v) < 0.05, r["touchdown_interp_ms"]
    assert r["touchdown_speed_ms"] >= r["touchdown_interp_ms"]
    assert abs(r["pad_error_m"]) < 1.0
    # the template lands on the droneship at 300 km: an RTLS miss
    r = L.fly_booster_landing(BOOSTER_SW, S1, 30.0, pad="rtls")
    assert r["outcome"] == "missed_zone", r["outcome"]
    # docs-only ASDS rule (no deck radius): any touchdown in [20, 680] km
    r = L.fly_booster_landing(_src(BOOSTER_SW, TARGET_DR=310000.0), S1, 30.0,
                              droneship_downrange_m=300000.0)
    assert r["outcome"] == "missed_zone" and r["pad_error_m"] > 9000.0
    r = L.fly_booster_landing(_src(BOOSTER_SW, TARGET_DR=310000.0), S1, 30.0,
                              droneship_downrange_m=300000.0,
                              asds_radius_m=None)
    assert r["outcome"] == "landed"


def test_descent_outcomes_and_divert_cost():
    # coast from 500 m on the Moon: ~40 m/s
    st = {"alt_m": 500.0, "downrange_m": 0.0, "v_radial_ms": 0.0,
          "v_t_over_rot_ms": 0.0}
    r = L.fly_powered_descent(_coast, LANDER, 8.0, body="moon", state=st)
    assert r["outcome"] == "hard_landing"
    assert abs(r["touchdown_speed_ms"] - math.sqrt(2 * 1.62 * 500)) < 1.0
    r = L.fly_powered_descent(DESCENT_SW, LANDER, 0.3, body="moon",
                              payload_t=2.0)
    assert r["outcome"] == "fuel_exhausted_crash", r["outcome"]
    # no divert on 40 deg ground: tip-over
    r = L.fly_powered_descent(_src(DESCENT_SW, DIVERT_MS=0.0), LANDER, 8.0,
                              body="moon", payload_t=2.0,
                              terrain_slope_deg=40.0)
    assert r["outcome"] == "slope_tipover" and r["slope_eff_deg"] == 40.0
    # microgravity without the grapple
    r = L.fly_powered_descent(_src(DESCENT_SW, ANCHOR_ALT=-1.0), LANDER, 2.0,
                              body="phobos", payload_t=2.0)
    assert r["outcome"] == "no_anchor", r["outcome"]
    # divert: one start and one stop, each costing DIVERT_MS of delta-v
    r = L.fly_powered_descent(DESCENT_SW, LANDER, 8.0, body="moon",
                              payload_t=2.0, terrain_slope_deg=35.0)
    assert r["outcome"] == "landed"
    assert close(r["divert_dv_ms"], 20.0, 1e-9), r["divert_dv_ms"]
    assert r["lateral_travel_m"] >= (35.0 - 15.0) / 0.05 - 1e-6
    assert r["slope_eff_deg"] <= 28.0
    # divert commanded above 800 m is ignored (no travel, no cost)
    hi = {"alt_m": 3000.0, "downrange_m": 0.0, "v_radial_ms": 0.0,
          "v_t_over_rot_ms": 0.0}
    r = L.fly_powered_descent(lambda t, m: {"throttle": 0.0,
                                            "divert_cmd_ms": 12.0},
                              LANDER, 8.0, body="moon", state=hi,
                              max_time_s=5.0)
    assert r["lateral_travel_m"] == 0.0 and r["divert_dv_ms"] == 0.0


# ---------------------------------------------------------------- templates

def test_templates_lint_clean():
    for path in (BOOSTER_SW, DESCENT_SW):
        errs, warns = lint_vm.lint(open(path).read(), "step")
        assert errs == [] and warns == [], (path, errs, warns)


def _perturbed_booster_cases(n, seed):
    rng = random.Random(seed)
    out = []
    for k, c in enumerate(L.dispersion_cases(n, seed)):
        st = dict(L.STANDALONE_BOOSTER_START)
        if k >= 2:
            st["alt_m"] += rng.uniform(-5000.0, 5000.0)
            st["downrange_m"] += rng.uniform(-15000.0, 15000.0)
            st["v_radial_ms"] += rng.uniform(-60.0, 60.0)
            st["v_t_over_rot_ms"] += rng.uniform(-150.0, 150.0)
        out.append(dict(c, state=st))
    return out


def _check_booster(results):
    for r in results:
        assert r["outcome"] == "landed", (r["outcome"], r["error"])
        assert r["touchdown_speed_ms"] <= 3.0
        assert r["pad_error_m"] <= 500.0
        assert r["peak_q_pa"] <= 60000.0 and r["peak_g"] <= 13.0
        assert r["max_mem_bytes"] < 65536


def test_booster_template_asds_nominal_and_dispersed():
    r = L.fly_booster_landing(BOOSTER_SW, S1, 30.0, count_ops=True)
    _check_booster([r])
    assert r["max_ops_step"] < 2500, r["max_ops_step"]
    ok, results = L.sweep(L.fly_booster_landing, BOOSTER_SW,
                          _perturbed_booster_cases(20, 4), S1, 25.0)
    _check_booster(results)
    assert ok == 20


def test_booster_template_rtls():
    src = _src(BOOSTER_SW, TARGET_DR=0.0)
    ok, results = L.sweep(L.fly_booster_landing, src,
                          _perturbed_booster_cases(8, 9), S1, 60.0,
                          pad="rtls")
    _check_booster(results)


def test_descent_template_bodies_and_slopes():
    step = f2.load_vm_script(DESCENT_SW)
    plan = (("moon", 8.0, 0.0), ("moon", 8.0, 35.0), ("mars", 8.0, 30.0),
            ("belt_psyche", 3.0, 30.0), ("phobos", 2.0, 0.0),
            ("phobos", 2.0, 40.0))
    for body, fuel, slope in plan:
        for c in L.dispersion_cases(4, 17):
            r = L.fly_powered_descent(step, LANDER, fuel, body=body,
                                      payload_t=2.0, terrain_slope_deg=slope,
                                      **c)
            assert r["outcome"] == "landed", (body, slope, r["outcome"])
            assert r["touchdown_speed_ms"] <= 0.5 * r["touchdown_limit_ms"]
            assert r["slope_eff_deg"] <= 20.0
            assert r["fuel_left_t"] > 0.5
            if body == "phobos":
                assert r["anchor"] and r["microgravity"]


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok   ", name)
            except Exception as exc:  # noqa: BLE001
                fails += 1
                print("FAIL ", name, "->", repr(exc)[:400])
    sys.exit(1 if fails else 0)
