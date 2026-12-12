"""Tests for the Space Race-specific modules: VM linter, rocket math, the 2D
flight twin, flight_sw/ascent.py, catalog ephemeris and the transfer planner.

    python3 tests/test_spacerace.py        (pytest also works)
"""
import math
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import astrokit as ak  # noqa: E402
from astrokit import flight2d as f2  # noqa: E402
import lint_vm  # noqa: E402

ASCENT = os.path.join(ROOT, "flight_sw", "ascent.py")
RNG = random.Random(20261212)


def close(a, b, tol):
    return abs(a - b) <= tol * max(1.0, abs(b))


def demo_vehicle():
    sys.path.insert(0, os.path.join(ROOT, "examples"))
    import ascent2d_demo as demo
    v = demo.VEHICLE
    return f2.build_vehicle(v["stages"], v["fairing"], v["payload_mass_t"])


# ---------------------------------------------------------------- VM linter

def test_lint_accepts_template():
    errs, warns = lint_vm.lint(open(ASCENT).read(), "step")
    assert errs == [] and warns == [], (errs, warns)


def test_lint_rejects_forbidden_and_flags_unverified():
    bad = (
        "import os\n"
        "from math import sqrt\n"
        "def helper(x):\n"
        "    if x is None:\n"
        "        return [i for i in range(3)]\n"
        "    try:\n"
        "        y = lambda z: z\n"
        "    except Exception:\n"
        "        pass\n"
        "    x //= 2\n"
        "    print(x)\n"
        "    return helper(x=1)\n")
    errs, warns = lint_vm.lint(bad, "step")
    text = "\n".join(errs)
    for frag in ("only 'import math'", "from ... import", "is / is not",
                 "try/except", "lambda", "//=", "print is not defined",
                 "missing top-level entry point"):
        assert frag in text, (frag, errs)
    wtext = "\n".join(warns)
    assert "list comprehension" in wtext and "keyword" in wtext, warns
    ok = ("import math\n"
          "def step(telem, mem):\n"
          "    v = telem.get('alt_m', 0.0)\n"
          "    mem['n'] = mem.get('n', 0) + 1\n"
          "    x = clamp(v, 0.0, 1.0) if v > 0 else math.pi\n"
          "    for i in range(3):\n"
          "        x += 1\n"
          "    return {'throttle': 1.0, 'pitch_deg': 90.0 if x not in [5] else 0.0}\n")
    errs, warns = lint_vm.lint(ok, "step")
    assert errs == [] and warns == [], (errs, warns)
    # the official cookbook style (tuples, math.sqrt) is clean
    errs, warns = lint_vm.lint(
        "import math\n"
        "def ap(t):\n"
        "    return (math.sqrt(t['r_m']), 1.0, 2.0)\n"
        "def step(telem, mem):\n"
        "    a, b, c = ap(telem)\n"
        "    return {'throttle': 0.0, 'pitch_deg': a}\n", "step")
    assert errs == [] and warns == [], (errs, warns)
    errs, _ = lint_vm.lint("def step(telem, mem):\n    return {}\n"
                           + "#" * 25000, "step")
    assert any("bytes" in e for e in errs)


# ---------------------------------------------------------------- rocket math

def test_rocket_equation_and_split():
    dv = ak.delta_v_ms(342.0, 100.0, 40.0)
    assert close(dv, 342.0 * 9.80665 * math.log(2.5), 1e-12)
    assert close(ak.propellant_for_dv(dv, 342.0, 100.0), 60.0, 1e-12)
    assert close(ak.propellant_for_dv_dry(dv, 342.0, 40.0), 60.0, 1e-12)
    sp = ak.propellant_split("methalox", 100.0)
    assert close(sp["lox_tonnes"], 78.0, 1e-12)
    assert close(sp["lch4_tonnes"], 22.0, 1e-12)
    assert ak.propellant_split("xenon_hall", 5.0) == {"xenon_tonnes": 5.0}


def test_nozzle_and_dry_mass():
    # eps 8 -> 0.91 Isp_base; eps 120 -> 1.04 Isp_base
    assert close(ak.isp_vac_s("kerolox", 8.0), 342.0 * 0.91, 1e-12)
    assert close(ak.isp_vac_s("kerolox", 120.0), 342.0 * 1.04, 1e-12)
    # sea level, eps 16: loss = 0.045 + 0.0072*16 = 0.1602
    assert close(ak.backpressure_eta(101325.0, 16.0), 1.0 - 0.1602, 1e-12)
    assert ak.backpressure_eta(0.0, 120.0) == 1.0
    assert ak.backpressure_eta(1e7, 120.0) == 0.28       # loss capped 0.72
    # methalox 410 t, 9 x 1100 kN, eps 22, reusable (the docs' StageSpec)
    m = ak.dry_mass_floor_t("methalox", 410.0, 9, 1100.0, 22.0, reusable=True)
    want = (410 * 0.048 + max(9900 / 1150.0, 0.72) + 0.004 * 14
            + min(4.5, 0.6 + 0.012 * 410) + 0.45)
    assert close(m, want, 1e-12)
    for bad in ({"propellant": "methalox", "propellant_mass_t": 700.0,
                 "engine_count": 9, "thrust_per_engine_kn": 1000.0},
                {"propellant": "methalox", "propellant_mass_t": 300.0,
                 "engine_count": 33, "thrust_per_engine_kn": 1000.0},
                {"propellant": "methalox", "propellant_mass_t": 300.0,
                 "engine_count": 9, "thrust_per_engine_kn": 1000.0,
                 "nozzle_expansion_ratio": 7.0}):
        try:
            ak.validate_stage(bad, 0)
        except ValueError:
            continue
        raise AssertionError("bad stage accepted: %r" % bad)


# ---------------------------------------------------------------- flight twin

def test_atmosphere_and_drag_formulas():
    rho, p, a, h = f2.atmosphere(5000.0)
    decay = math.exp(-5000.0 / (1.04 * 8400.0))
    assert close(rho, 1.225 * decay, 1e-12) and close(p, 101325.0 * decay,
                                                       1e-12)
    assert close(a, math.sqrt(401.8 * (288.0 - 0.0055 * 5000.0)), 1e-12)
    rho, _, _, _ = f2.atmosphere(107000.0)                 # inside the taper
    assert close(rho, 1.225 * math.exp(-107000.0 / (0.9 * 8400.0)) * 0.5,
                 1e-12)
    assert f2.atmosphere(110000.0)[0] == 0.0
    rho, _, _, h = f2.atmosphere(1000.0, elevation_m=500.0)
    assert h == 1500.0
    assert f2.atmosphere(1000.0, body="moon")[0] == 0.0
    cd, aref = f2.ascent_cd(1.05, {"diameter_m": 5.0, "length_m": 12.0}, True)
    assert close(cd, 0.34 / math.sqrt(2.4) + 0.28, 1e-12)
    assert close(aref, math.pi * 6.25, 1e-12)
    cd_off, aref = f2.ascent_cd(0.5, None, False)
    base = min(0.34, max(0.14, 0.34 / math.sqrt(2.8)))
    assert aref == 16.0
    assert close(cd_off, (base + 0.28 * math.exp(-((0.5 - 1.05) / 0.32) ** 2))
                 * 2.75, 1e-12)


def _coast_step(telem, mem):
    return {"throttle": 0.0, "pitch_deg": 0.0}


def test_vacuum_coast_conserves_energy_and_momentum():
    # Moon (airless): start in a circular-ish orbit by hand via a burn-free
    # vehicle; check vis-viva energy and r*v_t are conserved.
    veh = f2.build_vehicle([{"propellant": "methalox", "propellant_mass_t": 1.0,
                             "engine_count": 1, "thrust_per_engine_kn": 10.0}])
    fl = f2._Flight(veh, "moon", 0.0, 90.0, 0.0, 100e3, 1.0, 1.0, 0.0, 0.0)
    r = fl.R + 100e3
    y = [r, 0.0, 50.0, math.sqrt(fl.mu / r) * 1.02, fl.mass_kg()]
    cmd = {"throttle": 0.0, "pitch_deg": 0.0, "active_engines": 1}

    def inv(y):
        return (0.5 * (y[2] ** 2 + y[3] ** 2) - fl.mu / y[0], y[0] * y[3])
    e0, h0 = inv(y)
    for _ in range(2000):
        k1 = fl.deriv(y, cmd, 1.0)
        k2 = fl.deriv([a + 0.25 * b for a, b in zip(y, k1)], cmd, 1.0)
        k3 = fl.deriv([a + 0.25 * b for a, b in zip(y, k2)], cmd, 1.0)
        k4 = fl.deriv([a + 0.5 * b for a, b in zip(y, k3)], cmd, 1.0)
        y = [a + 0.5 / 6 * (b + 2 * c + 2 * d + e)
             for a, b, c, d, e in zip(y, k1, k2, k3, k4)]
    e1, h1 = inv(y)
    assert close(e1, e0, 1e-9) and close(h1, h0, 1e-9), (e0, e1, h0, h1)


def test_powered_vacuum_flight_matches_rocket_equation():
    # Full burn from the airless Moon: dv_expended must equal Tsiolkovsky
    # with Isp_vac (no backpressure, no drag), whatever the steering.
    stage = {"propellant": "methalox", "propellant_mass_t": 5.0,
             "engine_count": 1, "thrust_per_engine_kn": 50.0,
             "nozzle_expansion_ratio": 80.0}
    veh = f2.build_vehicle([stage])
    s = veh["stages"][0]
    m0 = s["dry_mass_t"] + s["propellant_mass_t"]
    dv_ideal = ak.delta_v_ms(s["isp_vac_s"], m0, s["dry_mass_t"])

    def burn(telem, mem):
        return {"throttle": 1.0, "pitch_deg": 30.0}
    r = f2.fly_ascent(burn, veh, 0.0, 90.0, 100e3, body="moon",
                      max_time_s=2000.0)
    assert r["outcome"] == "no_seco_at_burnout", r["outcome"]
    assert abs(r["delta_v_expended_ms"] - dv_ideal) < 1e-6 * dv_ideal, (
        r["delta_v_expended_ms"], dv_ideal)
    assert close(r["propellant_used_t"], 5.0, 1e-9)


def test_telem_has_raw_keys_only():
    seen = {}

    def spy(telem, mem):
        seen.update(telem)
        return {"throttle": 1.0, "pitch_deg": 90.0}
    f2.fly_ascent(spy, demo_vehicle(), max_time_s=5.0)
    for k in f2.FORBIDDEN_TELEM:
        assert k not in seen, k
    for k in ("r_m", "body_mu_m3_s2", "v_radial_ms", "v_tangential_ms",
              "dyn_pressure_pa", "max_q_limit_pa", "mass_t", "stage_fuel_t",
              "max_thrust_kn", "isp_eff_s", "fairing_attached", "min_throttle"):
        assert k in seen, k
    assert close(seen["rot_vel_ms"], 465.1 * math.cos(math.radians(28.57))
                 * math.sin(math.radians(45.0)), 1e-12)


def test_envelope_rud_and_script_errors():
    veh = demo_vehicle()

    def flat(telem, mem):                     # pitch over at liftoff
        return {"throttle": 1.0, "pitch_deg": 0.0 if telem["t"] > 5 else 90.0}
    r = f2.fly_ascent(flat, veh)
    assert r["outcome"] in ("rud_aoa_q", "rud_max_q", "impact"), r["outcome"]

    def bad_throttle(telem, mem):
        return {"throttle": 1.5, "pitch_deg": 90.0}
    r = f2.fly_ascent(bad_throttle, veh)
    assert r["outcome"] == "script_error" and "throttle" in r["error"]

    def crash(telem, mem):
        return telem["apoapsis_m"]            # helper the VM doesn't provide
    r = f2.fly_ascent(crash, veh)
    assert r["outcome"] == "script_error" and "KeyError" in r["error"]

    # heavy single stage with a tiny payload: overloads past 13 g
    st = {"propellant": "methalox", "propellant_mass_t": 100.0,
          "engine_count": 9, "thrust_per_engine_kn": 2000.0}
    hot = f2.build_vehicle([st], {"diameter_m": 3.0, "length_m": 8.0}, 0.0)

    def full(telem, mem):
        return {"throttle": 1.0, "pitch_deg": 89.0}
    r = f2.fly_ascent(full, hot)
    assert r["outcome"] in ("rud_g_load", "rud_max_q"), r["outcome"]
    assert r["peak_g"] > 13.0 or r["peak_q_pa"] > 52000.0


def test_vm_loader_restricts_builtins():
    step = f2.load_vm_script("def step(telem, mem):\n"
                             "    return {'throttle': clamp(2.0, 0.0, 1.0),"
                             " 'pitch_deg': degrees(atan2(1.0, 0.0))}\n")
    assert step({}, {}) == {"throttle": 1.0, "pitch_deg": 90.0}
    for src in ("import os\ndef step(t, m):\n    return {}\n",
                "def step(t, m):\n    print('x')\n    return {}\n"):
        try:
            f2.load_vm_script(src)({}, {})
        except (ImportError, NameError):
            continue
        raise AssertionError("VM namespace leaked: %r" % src)


def test_template_reaches_orbit_under_dispersions():
    veh = demo_vehicle()
    step = f2.load_vm_script(ASCENT)
    az = ak.launch_azimuth_deg(28.57, 51.64)
    r = f2.fly_ascent(step, veh, 28.57, az, 400e3, count_ops=True)
    assert r["outcome"] == "orbit", r
    assert r["periapsis_m"] > 350e3 and r["apoapsis_m"] < 450e3
    assert r["peak_q_pa"] < 45000.0 and r["peak_g"] < 10.0
    assert r["max_ops_step"] < 400                    # far under 4,000 ops
    for shear in (0.0, 52.0):
        ok, res = f2.sweep(step, veh, f2.dispersion_cases(6, seed=2),
                           lat_deg=28.57, az_deg=az, target_alt_m=400e3,
                           live_wind_shear_ms=shear)
        assert ok == 6, [x["outcome"] for x in res]


# ---------------------------------------------------------------- ephemeris

def _cookbook_position(elem, tick):
    # verbatim from /cookbooks/astrodynamics-workbench (kepler_position_km)
    def solve_kepler_e(mean_anom_rad, ecc, iters=12):
        m = math.remainder(mean_anom_rad, math.tau)
        e_anom = m if ecc < 0.8 else math.pi
        for _ in range(iters):
            f = e_anom - ecc * math.sin(e_anom) - m
            fp = 1.0 - ecc * math.cos(e_anom)
            delta = f / fp
            e_anom -= delta
            if abs(delta) < 1e-12:
                break
        return e_anom
    t_hours = tick * 8.64
    a = elem["semi_major_axis_km"]
    ecc = elem["eccentricity"]
    m = math.radians(elem["mean_anomaly_epoch_deg"]) + math.tau * (
        t_hours / elem["orbital_period_hours"])
    E = solve_kepler_e(m, ecc)
    x_p = a * (math.cos(E) - ecc)
    y_p = a * math.sqrt(max(0.0, 1.0 - ecc * ecc)) * math.sin(E)
    inc = math.radians(elem["inclination_deg"])
    raan = math.radians(elem["lon_asc_node_deg"])
    argp = math.radians(elem["arg_periapsis_deg"])
    cO, sO = math.cos(raan), math.sin(raan)
    cw, sw = math.cos(argp), math.sin(argp)
    ci, si = math.cos(inc), math.sin(inc)
    return ((cO * cw - sO * sw * ci) * x_p + (-cO * sw - sO * cw * ci) * y_p,
            (sO * cw + cO * sw * ci) * x_p + (-sO * sw + cO * cw * ci) * y_p,
            (sw * si) * x_p + (cw * si) * y_p)


def _rand_elem(mu=ak.MU_SUN):
    a = RNG.uniform(0.3, 5.0) * ak.AU_KM
    return {"semi_major_axis_km": a, "eccentricity": RNG.uniform(0.0, 0.7),
            "inclination_deg": RNG.uniform(0.0, 170.0),
            "lon_asc_node_deg": RNG.uniform(0.0, 360.0),
            "arg_periapsis_deg": RNG.uniform(0.0, 360.0),
            "mean_anomaly_epoch_deg": RNG.uniform(0.0, 360.0),
            "orbital_period_hours": 2 * math.pi * math.sqrt(a ** 3 / mu)
            / 3600.0}


def test_ephemeris_matches_cookbook_and_elements():
    for _ in range(300):
        el = _rand_elem()
        tick = RNG.randint(0, 10080)
        r, v = ak.elements_state(el, ak.tick_to_hours(tick))
        want = _cookbook_position(el, tick)
        assert max(abs(p - q) for p, q in zip(r, want)) < 1e-6 * el[
            "semi_major_axis_km"], (r, want)
        # velocity = derivative of position
        h = 60.0
        rp, _ = ak.elements_state(el, ak.tick_to_hours(tick) + h / 3600.0)
        rm, _ = ak.elements_state(el, ak.tick_to_hours(tick) - h / 3600.0)
        fd = [(p - m) / (2 * h) for p, m in zip(rp, rm)]
        assert max(abs(p - q) for p, q in zip(v, fd)) < 1e-6 * max(
            1.0, ak.vec.norm(v)), (v, fd)
        # round trip through astrokit.elements (period consistent with mu)
        got = ak.elements(r, v, mu=ak.MU_SUN)
        assert close(got["a"], el["semi_major_axis_km"], 1e-9)
        assert abs(got["e"] - el["eccentricity"]) < 1e-9
        assert abs(got["i"] - el["inclination_deg"]) < 1e-7


def test_node_chain_and_relative_state():
    nodes = [{"id": "earth", "parent": "Sun",
              "orbital_elements": _rand_elem()},
             {"id": "moon", "parent_body": "Earth",
              "orbital_elements": dict(_rand_elem(ak.MU_EARTH),
                                       semi_major_axis_km=384400.0,
                                       orbital_period_hours=655.7)}]
    assert ak.node_chain(nodes, "moon") == ["moon", "earth", "Sun"]
    r_m, _ = ak.node_state(nodes, "moon", tick=10)
    r_e, _ = ak.node_state(nodes, "earth", tick=10)
    r_rel, _ = ak.relative_state(nodes, "earth", "moon", tick=10)
    assert max(abs(a - b - c) for a, b, c in zip(r_m, r_e, r_rel)) < 1e-3
    assert close(ak.vec.norm(r_rel), 384400.0, 0.1)


# ---------------------------------------------------------------- transfers

def _circ(nid, a, inc, m0=0.0, parent="earth", mu=ak.MU_EARTH):
    return {"id": nid, "parent": parent, "orbital_elements": {
        "semi_major_axis_km": a, "eccentricity": 0.0, "inclination_deg": inc,
        "lon_asc_node_deg": 0.0, "arg_periapsis_deg": 0.0,
        "mean_anomaly_epoch_deg": m0,
        "orbital_period_hours": 2 * math.pi * math.sqrt(a ** 3 / mu) / 3600}}


def test_oberth_formula():
    b = ak.BODIES["earth"]
    rp = b["radius_km"] + 220.0
    vc = math.sqrt(ak.MU_EARTH / rp)
    assert close(ak.oberth_dv(3.0, "earth"),
                 math.sqrt(9.0 + 2 * vc * vc) - vc, 1e-12)
    assert close(ak.oberth_dv(0.0, mu=ak.MU_EARTH, r_park_km=rp),
                 (math.sqrt(2) - 1) * vc, 1e-12)


def test_leo_geo_transfer_near_hohmann():
    nodes = [{"id": "earth", "parent": "Sun"},
             _circ("leo_equatorial", 6778.0, 0.0),
             _circ("geo_ring", 42164.0, 0.0, m0=77.0)]
    best, table = ak.porkchop(nodes, "leo_equatorial", "geo_ring",
                              range(0, 40), ak.frange(3, 9, 0.02))
    r1, r2, mu = 6778.0, 42164.0, ak.MU_EARTH
    hoh = (math.sqrt(mu / r1) * (math.sqrt(2 * r2 / (r1 + r2)) - 1)
           + math.sqrt(mu / r2) * (1 - math.sqrt(2 * r1 / (r1 + r2))))
    # departures are tick-quantised and exact 180 deg is excluded
    assert hoh <= best["dv_total"] < 1.06 * hoh, (best, hoh)
    assert 4.0 < best["tof_hours"] < 7.5


def test_earth_mars_porkchop_plausible():
    au = ak.AU_KM
    nodes = [{"id": "earth", "parent": "Sun", "orbital_elements": {
                "semi_major_axis_km": au, "eccentricity": 0.0167,
                "inclination_deg": 0.0, "lon_asc_node_deg": 0.0,
                "arg_periapsis_deg": 102.9, "mean_anomaly_epoch_deg": 0.0,
                "orbital_period_hours": 8766.15}},
             {"id": "mars", "parent": "Sun", "orbital_elements": {
                "semi_major_axis_km": 1.5237 * au, "eccentricity": 0.0934,
                "inclination_deg": 1.85, "lon_asc_node_deg": 49.6,
                "arg_periapsis_deg": 286.5, "mean_anomaly_epoch_deg": 40.0,
                "orbital_period_hours": 16487.0}}]
    best, table = ak.porkchop(nodes, "earth", "mars", range(0, 2400, 20),
                              ak.frange(3000, 8000, 200))
    assert 5.0 < best["dv_total"] < 7.0, best         # LEO 220 -> LMO 250
    assert 3.0 < best["dv_eject"] < 4.5 and 1.5 < best["dv_capture"] < 3.0
    assert 4000 <= best["tof_hours"] <= 7000


def test_tof_range_and_central_body():
    for bad in (0.5, 200001.0, float("nan")):
        try:
            ak.check_tof_hours(bad)
        except ValueError:
            continue
        raise AssertionError("tof %r accepted" % bad)
    nodes = [{"id": "earth", "parent": "Sun"}, _circ("moonish", 384400.0, 5.0)]
    try:
        ak.porkchop(nodes, "earth", "moonish", [0], [100.0])
    except ValueError as exc:
        assert "central body" in str(exc)
    else:
        raise AssertionError("transfer from the central body accepted")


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
