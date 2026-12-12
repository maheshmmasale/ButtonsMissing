"""Tests for the reentry and docking twins (astrokit.reentry2d,
astrokit.docking) and their flight software templates.

    python3 tests/test_reentry_docking.py        (pytest also works)
"""
import math
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

from astrokit import reentry2d as re2  # noqa: E402
from astrokit import docking as dk  # noqa: E402
from astrokit import flight2d as f2  # noqa: E402
from astrokit.constants import BODIES  # noqa: E402
import lint_vm  # noqa: E402

REENTRY = os.path.join(ROOT, "flight_sw", "reentry.py")
DOCKING = os.path.join(ROOT, "flight_sw", "docking.py")
RNG = random.Random(20261212)

# The vehicle flight_sw/reentry.py is tuned for (SHIELD_D_M, LD_MAX)
SHIELD = {"diameter_m": 4.0, "ablator_mass_t": 0.6, "lift_to_drag": 0.3,
          "has_chutes": True}
RETRO = {"propellant": "methalox", "propellant_mass_t": 1.5,
         "engine_count": 4, "thrust_per_engine_kn": 80.0}
LUNAR_V = 11000.0
LUNAR_FPA = -5.8


def close(a, b, tol):
    return abs(a - b) <= tol * max(1.0, abs(b))


def const(aoa, bank, thr=0.0):
    def step(telem, mem):
        return {"aoa_cmd_deg": aoa, "bank_deg": bank, "throttle": thr}
    return step


def reentry_cases(n, seed=7, shear=(0.0, 0.0, 10.0)):
    """Sim dispersions (atm/thrust/wind) plus +-0.3 deg entry fpa error and
    live wind shear drawn from `shear`. Entry fpa is an *offset* here."""
    rng = random.Random(seed)
    out = []
    for c in re2.dispersion_cases(n, seed):
        c = dict(c)
        c["fpa_err"] = rng.uniform(-0.3, 0.3)
        c["live_wind_shear_ms"] = rng.choice(shear)
        out.append(c)
    return out


def fly_cases(step, mass_t, fpa, cases, **kw):
    res = []
    for c in cases:
        c = dict(c)
        err = c.pop("fpa_err")
        res.append(re2.fly_reentry(step, mass_t, SHIELD,
                                   entry_fpa_deg=fpa + err, **dict(kw, **c)))
    return res


# ---------------------------------------------------------------- formulas

def test_heating_formulas():
    k = BODIES["earth"]["k_sg"]
    assert re2.nose_radius_m(4.0) == 1.8 and re2.nose_radius_m(0.8) == 0.5
    assert close(re2.shield_area_m2(4.0), 4.0 * math.pi, 1e-12)
    for _ in range(50):
        rho = 10 ** RNG.uniform(-7, -1)
        v = RNG.uniform(100, 14000)
        rn = RNG.uniform(0.5, 6)
        assert close(re2.convective_heat_wm2(rho, v, rn, k),
                     k * math.sqrt(rho / rn) * v ** 3, 1e-12)
        qr = re2.radiative_heat_wm2(rho, v, rn)
        if v <= 9500:
            assert qr == 0.0
        else:
            assert close(qr, 1.6e4 * (rho / 0.002) ** 1.2
                         * ((v - 8500) / 1800) ** 5 * min(4.0, rn), 1e-12)
    # radiative R_n cap at 4 m
    assert re2.radiative_heat_wm2(1e-3, 11000, 9.0) == \
        re2.radiative_heat_wm2(1e-3, 11000, 4.0)
    assert re2.convective_heat_wm2(0.0, 8000, 1.0) == 0.0


def test_ablation_and_aero_formulas():
    a = re2.shield_area_m2(4.0)
    assert re2.ablation_rate_kgs(140000.0, a) == 0.0
    assert close(re2.ablation_rate_kgs(1.04e6, a), 9e5 * a / 1.8e7, 1e-12)
    assert re2.cd_belly(0.0) == 1.35
    assert close(re2.cd_belly(-30.0), 2.30, 1e-12)
    assert close(re2.cd_belly(15.0), 1.825, 1e-12)
    assert close(re2.lift_vertical_n(1000.0, 0.3, 30.0, 0.0), 300.0, 1e-12)
    assert close(re2.lift_vertical_n(1000.0, 0.3, 15.0, 60.0), 75.0, 1e-12)
    assert close(re2.lift_vertical_n(1000.0, 0.3, 30.0, 180.0), -300.0, 1e-12)
    assert close(re2.lift_vertical_n(1000.0, 0.3, -30.0, 0.0), -300.0, 1e-12)
    # chute sizing: 14 t at 7.5 m/s at sea level on Earth, nothing on Mars
    cda = re2.chute_cda_m2("earth", True)
    assert close(math.sqrt(2 * 14000 * 9.80665 / (1.225 * cda)), 7.5, 1e-9)
    assert re2.chute_cda_m2("mars", True) == 0.0
    assert re2.chute_cda_m2("earth", False) == 0.0
    v, fpa, h = re2.default_entry("earth")
    assert close(v, 1.03 * 7772.5, 1e-12) and fpa == -3.5 and h == 110000.0
    for bad in ({"diameter_m": 4, "ablator_mass_t": 1, "lift_to_drag": 0.7},
                {"diameter_m": -1, "ablator_mass_t": 1, "lift_to_drag": 0.1}):
        try:
            re2.validate_heatshield(bad)
        except ValueError:
            pass
        else:
            raise AssertionError("bad heatshield accepted: %r" % bad)


def test_twin_telemetry_matches_formulas():
    r = re2.fly_reentry(const(20.0, 45.0), 8.0, SHIELD,
                        entry_speed_ms=LUNAR_V, entry_fpa_deg=-6.0,
                        record_every=1, stop_below_speed_ms=3000.0)
    hist = [h for h in r["history"] if h["heat_flux_wm2"] > 1e4]
    assert len(hist) > 20
    k = BODIES["earth"]["k_sg"]
    rn = re2.nose_radius_m(4.0)
    saw_rad = False
    for h in hist:
        rho = 2.0 * h["dyn_pressure_pa"] / h["v_air_ms"] ** 2
        assert close(h["convective_heat_wm2"],
                     k * math.sqrt(rho / rn) * h["v_air_ms"] ** 3, 1e-9)
        assert close(h["heat_flux_wm2"], h["convective_heat_wm2"]
                     + h["radiative_heat_wm2"], 1e-12)
        saw_rad = saw_rad or h["radiative_heat_wm2"] > 0
        # g_load = |D + L_vert| / (m g0), with D from C_D_belly * A_s
        d = h["dyn_pressure_pa"] * re2.cd_belly(20.0) * 4.0 * math.pi
        lv = re2.lift_vertical_n(d, 0.3, 20.0, 45.0)
        assert close(h["g_load"], math.hypot(d, lv) / (h["mass_t"] * 1000.0)
                     / 9.80665, 1e-9)
    assert saw_rad
    # ablated mass leaves the vehicle
    assert close(r["final_mass_t"], 8.0 - r["ablator_used_t"], 1e-9)
    assert r["ablator_used_t"] > 0


# ---------------------------------------------------------------- outcomes

def test_reentry_outcomes():
    o = lambda r: r["outcome"]  # noqa: E731
    assert o(re2.fly_reentry(const(30, 0), 8.0, SHIELD)) == "landed"
    assert o(re2.fly_reentry(const(30, 180), 8.0, SHIELD)) == "rud_g_load"
    assert o(re2.fly_reentry(const(30, 0), 8.0, dict(SHIELD,
             ablator_mass_t=0.0))) == "rud_burn_through"
    assert o(re2.fly_reentry(const(30, 0), 8.0, SHIELD,
                             entry_speed_ms=LUNAR_V)) == "skip_out"
    r = re2.fly_reentry(const(30, 0), 8.0, dict(SHIELD, has_chutes=False))
    assert o(r) == "hard_landing" and r["touchdown_speed_ms"] > 30
    # 14 t is the chute limit: lands; 18 t under the same canopy does not
    assert o(re2.fly_reentry(const(30, 0), 14.0, SHIELD)) == "landed"
    assert o(re2.fly_reentry(const(30, 0), 18.0, SHIELD)) == "hard_landing"
    assert o(re2.fly_reentry(const(31, 0), 8.0, SHIELD)) == "script_error"
    assert o(re2.fly_reentry(const(0, 0, 0.5), 8.0, SHIELD,
                             max_time_s=50.0)) == "timeout"
    r = re2.fly_reentry(const(0, 0, 0.5), 8.0, SHIELD, max_time_s=1.0)
    assert r["warnings"], "throttle without a stage should warn"
    try:
        re2.fly_reentry(const(0, 0), 1.0, SHIELD, stage=RETRO)
    except ValueError:
        pass
    else:
        raise AssertionError("mass below ablator + stage accepted")


def test_entry_corridor():
    c = re2.entry_corridor(8.0, SHIELD, fpa_min=-12.0, grid=1.0, tol=0.1)
    assert c["steep_fpa_deg"] is not None and c["shallow_fpa_deg"] is not None
    assert -10.0 < c["steep_fpa_deg"] < -6.0, c["steep_fpa_deg"]
    assert -2.0 < c["shallow_fpa_deg"] < -0.1, c["shallow_fpa_deg"]
    lun = re2.entry_corridor(8.0, SHIELD, entry_speed_ms=LUNAR_V,
                             fpa_min=-12.0, grid=1.0, tol=0.1)
    # lunar-return corridor is narrower and contains the template's -5.8
    assert lun["steep_fpa_deg"] < LUNAR_FPA < lun["shallow_fpa_deg"]
    assert (lun["shallow_fpa_deg"] - lun["steep_fpa_deg"]
            < c["shallow_fpa_deg"] - c["steep_fpa_deg"])


# ---------------------------------------------------------------- template

def test_reentry_template_lint_clean():
    errs, warns = lint_vm.lint(open(REENTRY).read(), "step")
    assert errs == [] and warns == [], (errs, warns)


def _check_reentry(results, g_max=14.5):
    for r in results:
        assert r["outcome"] == "landed", (r["outcome"], r["error"],
                                          r["entry_fpa_deg"])
        assert r["peak_g"] < g_max and r["touchdown_speed_ms"] <= 8.0
        assert r["ablator_margin"] > 0.5


def test_reentry_template_leo_and_lunar():
    step = f2.load_vm_script(REENTRY)
    r = re2.fly_reentry(step, 8.0, SHIELD, count_ops=True)
    assert r["outcome"] == "landed" and r["peak_g"] < 6.0, r
    assert r["max_ops_step"] < 400 and r["max_mem_bytes"] < 1000
    _check_reentry(fly_cases(step, 8.0, -3.5, reentry_cases(12)), 6.0)
    _check_reentry(fly_cases(step, 8.0, LUNAR_FPA, reentry_cases(12),
                             entry_speed_ms=LUNAR_V), 10.0)
    # wide fpa range on the LEO return
    for fpa in (-1.0, -2.0, -5.0, -6.5):
        _check_reentry([re2.fly_reentry(step, 8.0, SHIELD,
                                        entry_fpa_deg=fpa)])


def test_reentry_template_retro_above_chute_limit():
    step = f2.load_vm_script(REENTRY)
    for kw in ({}, {"entry_speed_ms": LUNAR_V}):
        fpa = LUNAR_FPA if kw else -3.5
        res = fly_cases(step, 20.0, fpa, reentry_cases(8, seed=3),
                        stage=RETRO, **kw)
        _check_reentry(res, 10.0)
        assert all(0.0 < r["propellant_used_t"] < 1.5 for r in res)
    # the same vehicle without the burn hits the ground too fast
    r = re2.fly_reentry(const(30, 0), 20.0, SHIELD, stage=RETRO)
    assert r["outcome"] == "hard_landing"


def test_reentry_template_downrange_target():
    src = open(REENTRY).read()
    assert "TARGET_DOWNRANGE_M = 0.0" in src
    for tgt, v, fpa in ((1800e3, None, -3.5), (1500e3, None, -3.5),
                        (2200e3, LUNAR_V, LUNAR_FPA)):
        step = f2.load_vm_script(src.replace(
            "TARGET_DOWNRANGE_M = 0.0", "TARGET_DOWNRANGE_M = %r" % tgt))
        r = re2.fly_reentry(step, 8.0, SHIELD, entry_speed_ms=v,
                            entry_fpa_deg=fpa)
        assert r["outcome"] == "landed"
        assert abs(r["downrange_m"] - tgt) < 60e3, (tgt, r["downrange_m"])


# ---------------------------------------------------------------- CW

def test_cw_closed_form_matches_rk4():
    n = dk.mean_motion(400e3)
    assert close(n, math.sqrt(398600.4418e9 / 6771e3 ** 3), 1e-12)
    for _ in range(20):
        s0 = [RNG.uniform(-500, 500), RNG.uniform(-500, 500),
              RNG.uniform(-1, 1), RNG.uniform(-1, 1)]
        s = list(s0)
        for _ in range(1800):          # 900 s
            s = dk.cw_rk4_step(s, n)
        ref = dk.cw_state(s0, n, 900.0)
        for a, b in zip(s, ref):
            assert abs(a - b) < 1e-6, (s, ref)
    # STM at t=0 is the identity, and composes
    phi = dk.cw_stm(n, 0.0)
    assert all(abs(phi[i][j] - (i == j)) < 1e-15 for i in range(4)
               for j in range(4))
    s0 = [10.0, -200.0, 0.1, 0.02]
    a = dk.cw_state(dk.cw_state(s0, n, 300.0), n, 500.0)
    b = dk.cw_state(s0, n, 800.0)
    assert all(abs(p - q) < 1e-9 for p, q in zip(a, b))
    # a point on V-bar at rest stays put; an R-bar offset drifts backwards
    assert dk.cw_state([0, -300, 0, 0], n, 900) == [0, -300, 0, 0]
    assert dk.cw_state([10, 0, 0, 0], n, 900)[1] < -10


def test_cw_targeting():
    n = dk.mean_motion(400e3)
    s0 = [30.0, -400.0, 0.05, 0.0]
    dv, v_arr, tot = dk.cw_targeting(s0, (0.0, -20.0), n, 600.0)
    sf = dk.cw_state([s0[0], s0[1], s0[2] + dv[0], s0[3] + dv[1]], n, 600.0)
    assert abs(sf[0]) < 1e-6 and abs(sf[1] + 20.0) < 1e-6
    assert close(tot, math.hypot(*dv) + math.hypot(*v_arr), 1e-12)


def test_twin_coasts_like_closed_form():
    n = dk.mean_motion(400e3)
    zero = lambda telem, mem: {"thrust_x": 0.0, "thrust_y": 0.0}  # noqa
    s0 = (20.0, -400.0, 0.0, 0.05)
    r = dk.fly_docking(zero, start=s0, n=n)
    ref = dk.cw_state(list(s0), n, 900.0)
    assert r["outcome"] == "timeout_900s" and r["t"] == 900.0
    assert abs(r["x"] - ref[0]) < 1e-6 and abs(r["y"] - ref[1]) < 1e-6
    assert r["rcs_fuel_used_t"] == 0.0


def test_twin_thrust_and_fuel():
    n = dk.mean_motion(400e3)
    push = lambda telem, mem: {"thrust_x": 0.0, "thrust_y": 0.5}  # noqa
    r = dk.fly_docking(push, start=(0.0, -5000.0, 0.0, 0.0), n=n,
                       max_time_s=10.0, mass_t=10.0, rcs_fuel_t=0.2)
    # 0.225 m/s^2 for 10 s along y: ~11.25 m, ~2.25 m/s (CW terms tiny)
    assert abs(r["vy"] - 2.25) < 0.01 and abs(r["y"] + 5000 - 11.25) < 0.05
    m_dot = 10000.0 * 0.225 / (290.0 * 9.80665)
    assert close(r["rcs_fuel_used_t"] * 1000.0, m_dot * 10.0, 0.01)


def test_docking_outcomes():
    def at(ax, ay):
        return lambda telem, mem: {"thrust_x": ax, "thrust_y": ay}

    def toward(speed):
        def step(telem, mem):
            # simple P law straight at the target with a fixed speed
            rng = max(1e-6, telem["range_m"])
            vx_d = -telem["rel_x_m"] / rng * speed
            vy_d = -telem["rel_y_m"] / rng * speed
            a = telem["max_rcs_accel_ms2"]
            return {"thrust_x": clamp((vx_d - telem["rel_vx_ms"]) / a),
                    "thrust_y": clamp((vy_d - telem["rel_vy_ms"]) / a)}
        return step

    def clamp(v):
        return max(-1.0, min(1.0, v))

    o = lambda r: r["outcome"]  # noqa: E731
    assert o(dk.fly_docking(toward(0.2), start=(0, -40, 0, 0))) == "captured"
    assert o(dk.fly_docking(toward(2.0), start=(0, -40, 0, 0))) == "collision"
    assert o(dk.fly_docking(toward(0.2), start=(30, 0, 0, 0))) == "missed_cone"
    assert o(dk.fly_docking(at(0, 0))) == "timeout_900s"
    assert o(dk.fly_docking(at(0.0, -1.0), rcs_fuel_t=0.001)) == "rcs_fuel_out"
    assert o(dk.fly_docking(at(1.5, 0))) == "script_error"
    # a fast pass through the sphere between samples is still a collision
    r = dk.fly_docking(at(0, 0), start=(0.0, -3.0, 0.0, 12.0))
    assert o(r) == "collision" and r["min_range_m"] < 2.2
    assert o(dk.fly_docking(at(0, 0), start=(0.3, -2.0, 0.0, 0.1))) == \
        "captured"
    assert close(dk.cone_angle_deg(1.0, -1.0), 45.0, 1e-12)
    assert close(dk.cone_angle_deg(0.0, 5.0), 180.0, 1e-12)


def test_docking_template_lint_clean():
    errs, warns = lint_vm.lint(open(DOCKING).read(), "step")
    assert errs == [] and warns == [], (errs, warns)


def test_docking_template_captures():
    step = f2.load_vm_script(DOCKING)
    starts = [dk.DEFAULT_START, (40, -250, 0, 0), (-60, -400, 0.1, -0.2),
              (100, -150, 0, 0), (0, -800, 0, 0), (30, 80, 0, 0),
              (0, 300, 0, 0), (-50, 0, 0, 0), (0, -30, 0, 0.5)]
    for s in starts:
        r = dk.fly_docking(step, start=s, count_ops=True)
        assert r["outcome"] == "captured", (s, r["outcome"], r["t"])
        assert r["speed_ms"] <= 0.45 and r["cone_angle_deg"] <= 18.0
        assert r["rcs_fuel_used_t"] < 0.05 and r["max_ops_step"] < 400
    n_ok, rs = dk.sweep_docking(step, dk.docking_cases(25))
    assert n_ok == 25, [r["outcome"] for r in rs]
    # other orbits (mean motion) and a weaker RCS
    for kw in ({"alt_m": 35786e3}, {"body": "moon", "alt_m": 100e3},
               {"max_rcs_accel_ms2": 0.1}):
        r = dk.fly_docking(step, **kw)
        assert r["outcome"] == "captured", (kw, r["outcome"])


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
