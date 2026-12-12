"""Run with `python -m pytest -q` or plain `python tests/test_astrokit.py`."""
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import astrokit as ak  # noqa: E402
from astrokit.vec import norm, sub, cross, add, scale  # noqa: E402


def close(a, b, tol):
    return abs(a - b) <= tol


def vclose(a, b, tol):
    return norm(sub(a, b)) <= tol


# ---------------------------------------------------------------- Lambert

def test_lambert_curtis_example_5_2():
    # Curtis, Orbital Mechanics for Engineering Students, Example 5.2
    r1 = (5000.0, 10000.0, 2100.0)
    r2 = (-14600.0, 2500.0, 7000.0)
    v1, v2 = ak.lambert(r1, r2, 3600.0)
    assert vclose(v1, (-5.9925, 1.9254, 3.2456), 2e-3), v1
    assert vclose(v2, (-3.3125, -4.1966, -0.38529), 2e-3), v2


def _roundtrip(r1, r2, tof, prograde=True):
    v1, v2 = ak.lambert(r1, r2, tof, prograde=prograde)
    r_end, v_end = ak.kepler(r1, v1, tof)
    assert vclose(r_end, r2, 1e-4 * norm(r2)), (r_end, r2)
    assert vclose(v_end, v2, 1e-6 * max(1.0, norm(v2)) + 1e-6), (v_end, v2)


def test_lambert_roundtrips():
    # short way, long way, retrograde, fast hyperbolic, slow near-parabolic
    _roundtrip((7000.0, 0.0, 0.0), (0.0, 9000.0, 1000.0), 2500.0)
    _roundtrip((7000.0, 0.0, 0.0), (-3000.0, -8000.0, 500.0), 7000.0)
    _roundtrip((7000.0, 0.0, 0.0), (0.0, 9000.0, 1000.0), 6000.0, prograde=False)
    _roundtrip((7000.0, 0.0, 0.0), (0.0, 42000.0, 0.0), 1200.0)
    _roundtrip((6800.0, 0.0, 0.0), (-50000.0, 380000.0, 20000.0), 4.5 * 86400)


def test_lambert_vs_rk4_no_j2():
    r1 = (7000.0, 0.0, 0.0)
    r2 = (-6000.0, 9000.0, 2000.0)
    tof = 5400.0
    v1, _ = ak.lambert(r1, r2, tof)
    d = ak.make_coast_deriv(j2=0.0)
    out = ak.propagate(d, 0.0, list(r1) + list(v1), tof, dt=1.0)
    assert vclose(tuple(out["y"][:3]), r2, 1e-3), out["y"][:3]


def test_lambert_rejects_180():
    try:
        ak.lambert((7000.0, 0, 0), (-9000.0, 0, 0), 4000.0)
    except ValueError:
        return
    raise AssertionError("expected ValueError for 180 deg transfer")


def test_sweep_recovers_hohmann():
    # LEO 7000 km -> GEO-radius rendezvous. Hohmann: 3.7707 km/s, 5.327 h.
    # The target is placed to arrive 179 deg downrange (180 exactly has no
    # transfer plane), so the best transfer is close to, but not exactly,
    # the Hohmann one: delta-v matches to ~0.02%, transfer time to ~0.75%.
    r_a, r_b = 7000.0, 42164.0
    mu = ak.MU_EARTH
    a_t = 0.5 * (r_a + r_b)
    t_h = math.pi * math.sqrt(a_t ** 3 / mu)
    dv_h = (math.sqrt(mu * (2 / r_a - 1 / a_t)) - math.sqrt(mu / r_a)
            + math.sqrt(mu / r_b) - math.sqrt(mu * (2 / r_b - 1 / a_t)))
    n_b = math.sqrt(mu / r_b ** 3)
    theta0 = math.degrees(math.radians(179.0) - n_b * t_h)
    r1, v1 = ak.circular_state(r_a, 0.0, 0.0)

    def target(ts):
        return ak.circular_state(r_b, theta0, ts)

    grid = ak.frange(t_h / 3600 - 1.0, t_h / 3600 + 1.0, 0.02)
    best, table = ak.sweep_tof(r1, v1, target, grid)
    assert len(table) > 50
    assert abs(best["dv_total"] / dv_h - 1.0) < 1e-3, (best["dv_total"], dv_h)
    assert abs(best["tof_hours"] / (t_h / 3600) - 1.0) < 0.01, best["tof_hours"]


def test_sweep_polar_orbit_uses_current_direction():
    # leaving a polar orbit: "prograde" must follow the current orbit, not +z
    r1, v1 = ak.circular_state(7000.0, 0.0, 0.0, inc_deg=90.0, raan_deg=0.0)

    def target(ts):
        return ak.circular_state(9000.0, 100.0, ts, inc_deg=90.0)

    grid = ak.frange(0.5, 3.0, 0.1)
    best, _ = ak.sweep_tof(r1, v1, target, grid)
    h_now = cross(r1, v1)
    h_tr = cross(r1, best["v1"])
    assert sum(a * b for a, b in zip(h_now, h_tr)) > 0
    # the retrograde option means reversing a 7.5 km/s orbit: far costlier
    worst, _ = ak.sweep_tof(r1, v1, target, grid, prograde=False)
    assert best["dv1"] < 3.0 < 10.0 < worst["dv1"], (best["dv1"], worst["dv1"])


# ----------------------------------------------------------------- Kepler

def test_kepler_full_period_returns_home():
    r0, v0 = (7000.0, 0.0, 0.0), (0.0, 7.2, 1.5)
    el = ak.elements(r0, v0)
    r, v = ak.kepler(r0, v0, el["period_s"])
    assert vclose(r, r0, 1e-5), r
    r, v = ak.kepler(r0, v0, -0.3 * el["period_s"])
    r2, _ = ak.kepler(r, v, 0.3 * el["period_s"])
    assert vclose(r2, r0, 1e-5)


def test_elements_circular_inclined():
    r, v = ak.circular_state(6778.0, 30.0, 0.0, inc_deg=51.6, raan_deg=120.0)
    el = ak.elements(r, v)
    assert close(el["i"], 51.6, 1e-9)
    assert close(el["raan"], 120.0, 1e-9)
    assert el["e"] < 1e-12
    assert close(el["rp"], 6778.0, 1e-6)


# -------------------------------------------------------------------- RK4

def test_rk4_energy_conservation():
    r0, v0 = (7000.0, 0.0, 0.0), (0.0, 7.0, 2.0)
    el = ak.elements(r0, v0)
    d = ak.make_coast_deriv(j2=0.0)
    out = ak.propagate(d, 0.0, list(r0) + list(v0), 10 * el["period_s"], dt=5.0)
    e1 = ak.elements(tuple(out["y"][:3]), tuple(out["y"][3:]))["energy"]
    assert abs((e1 - el["energy"]) / el["energy"]) < 1e-9


def test_j2_nodal_regression():
    # analytic: dRAAN/dt = -1.5 n J2 (Re/p)^2 cos i
    a, inc = 7000.0, 45.0
    r0, v0 = ak.circular_state(a, 0.0, 0.0, inc_deg=inc, raan_deg=0.0)
    n = math.sqrt(ak.MU_EARTH / a ** 3)
    # the sim has no J2 (J2_EARTH = 0); test the force model with the real one
    j2 = ak.J2_EARTH_REAL
    rate = -1.5 * n * j2 * (ak.R_EARTH / a) ** 2 * math.cos(math.radians(inc))
    T = 2 * math.pi / n
    d = ak.make_coast_deriv(j2=j2)
    out = ak.propagate(d, 0.0, list(r0) + list(v0), 5 * T, dt=10.0)
    raan_end = ak.elements(tuple(out["y"][:3]), tuple(out["y"][3:]))["raan"]
    drift = (raan_end + 180.0) % 360.0 - 180.0
    expected = math.degrees(rate * 5 * T)
    # osculating vs mean elements differ slightly; 5% is a clear pass
    assert abs(drift - expected) < 0.05 * abs(expected), (drift, expected)


def test_event_impact_detection():
    # drop from 100 km with no horizontal speed, no rotation
    r0 = (ak.R_EARTH + 100.0, 0.0, 0.0)
    d = ak.make_coast_deriv(j2=0.0)
    ev = [("impact", lambda t, s: math.sqrt(s[0]**2 + s[1]**2 + s[2]**2) - ak.R_EARTH)]
    out = ak.propagate(d, 0.0, list(r0) + [0.0, 0.0, 0.0], 3600.0, dt=1.0, events=ev)
    assert out["event"] == "impact"
    assert close(norm(out["y"][:3]), ak.R_EARTH, 1e-4)
    assert 140.0 < out["t"] < 150.0   # ~143 s free fall from 100 km


def test_rocket_equation_free_space():
    isp, T, m0, mf = 300.0, 1.0e6, 100000.0, 40000.0
    burn = (m0 - mf) * isp * ak.G0 / T

    def thrust(t, s):
        return (T, (1.0, 0.0, 0.0)) if s[6] > mf else (0.0, (1.0, 0.0, 0.0))

    d = ak.make_powered_deriv(thrust, isp, mf, mu=0.0, j2=0.0)
    y0 = [1e6, 0, 0, 0, 0, 0, m0]
    ev = [("burnout", lambda t, s: s[6] - mf)]
    out = ak.propagate(d, 0.0, y0, burn * 2, dt=0.5, events=ev)
    dv = out["y"][3] * 1000.0
    dv_ideal = isp * ak.G0 * math.log(m0 / mf)
    assert out["event"] == "burnout"
    # cutoff happens inside an RK4 stage, so timing is good to ~dt/100
    assert close(out["t"], burn, 1e-2)
    assert abs(dv - dv_ideal) < 0.01, (dv, dv_ideal)


# ---------------------------------------------------------------- azimuth

def _inclination_from_azimuth(lat, az_rot, speed_rel):
    pos, vsite = ak.site_state(lat, 0.0)
    up, east, north = ak.local_frame(pos)
    a = math.radians(az_rot)
    vrel = add(scale(east, speed_rel * math.sin(a)), scale(north, speed_rel * math.cos(a)))
    v = add(vrel, vsite)
    h = cross(pos, v)
    return math.degrees(math.acos(h[2] / norm(h))), norm(v)


def test_rotating_azimuth_hits_inclination():
    # the rotating-frame heading a real rocket flies (not what the server uses)
    for lat, inc in [(28.5, 51.6), (45.96, 51.6), (5.2, 5.2), (34.7, 97.8),
                     (13.7, 63.4), (-7.0, 30.0)]:
        for node in ("ascending", "descending"):
            az, v = ak.rotating_azimuth_deg(lat, inc, 200.0, node)
            got, vin = _inclination_from_azimuth(lat, az, v)
            assert close(got, inc, 1e-9), (lat, inc, node, got)
            assert close(vin, math.sqrt(ak.MU_EARTH / (ak.R_EARTH + 200.0)), 1e-9)


def test_azimuth_due_east_and_infeasible():
    assert close(ak.inertial_azimuth_deg(28.5, 28.5), 90.0, 1e-6)
    assert close(ak.launch_azimuth_deg(28.5, 28.5), 90.0, 1e-6)
    az, _ = ak.rotating_azimuth_deg(28.5, 28.5)
    assert close(az, 90.0, 1e-6)
    try:
        ak.inertial_azimuth_deg(45.0, 30.0)
    except ValueError:
        pass
    else:
        raise AssertionError("expected infeasible inclination to raise")


def test_server_azimuth_convention():
    # /docs/physics: cos(inc) = cos(lat) * sin(az). The cookbook's check:
    # Cape (28.57) -> leo_return (51.64) in corridor [35, 120] = 45.0 deg.
    for lat, inc in [(28.57, 51.64), (45.96, 51.6), (5.2, 5.2), (34.7, 97.6),
                     (-7.0, 30.0)]:
        for node in ("ascending", "descending"):
            az = ak.launch_azimuth_deg(lat, inc, node)
            assert close(ak.inclination_from_azimuth(lat, az), inc, 1e-9)
    r = ak.corridor_azimuth(28.57, 35.0, 120.0, 51.64, v_orb_ms=7668.0,
                            step_deg=0.25)
    assert (round(r["az_deg"], 3), round(r["v_rot_ms"], 2),
            round(r["dv_plane_ms"], 2)) == (45.0, 288.83, 3.95)
    r = ak.corridor_azimuth(28.57, 35.0, 120.0, 51.64)
    assert close(r["az_deg"], 44.9627, 1e-4) and r["dv_plane_ms"] < 1e-9
    # the rotating-frame value would miss by ~1.8 deg
    az_rot = ak.rotating_azimuth_deg(28.57, 51.64)[0]
    assert ak.inclination_from_azimuth(28.57, az_rot) - 51.64 > 1.5


def test_corridor_limits_and_wrap():
    # SSO from Vandenberg-like pad: only the descending (southward) solution
    r = ak.corridor_azimuth(34.7, 150.0, 210.0, 97.6)
    assert r["node"] == "descending" and r["dv_plane_ms"] < 1e-6
    # corridor that excludes the exact azimuth: pays a plane change
    r = ak.corridor_azimuth(28.57, 60.0, 120.0, 51.64)
    assert close(r["az_deg"], 60.0, 1e-9) and r["dv_plane_ms"] > 100.0
    # wrapping corridor through north
    r = ak.corridor_azimuth(60.0, 340.0, 20.0, 90.0)
    assert close(ak.inclination_from_azimuth(60.0, r["az_deg"]), 90.0, 1e-6)


def test_best_site_penalises_plane_change():
    sites = [("baikonur", 45.96), ("cape", 28.5), ("equator", 0.0)]
    rows = ak.best_site(sites, 0.0, alt_km=400.0)   # equatorial target
    assert rows[0]["site"] == "equator"
    assert rows[0]["dv_plane_ms"] < 1e-6
    baik = [r for r in rows if r["site"] == "baikonur"][0]
    assert baik["dv_plane_ms"] > 5000.0               # ~46 deg at LEO speed
    # for 51.6 deg everyone reaches directly
    rows = ak.best_site(sites, 51.6)
    assert all(r["dv_plane_ms"] < 1e-6 for r in rows)
    # catalog records with corridors are accepted
    rows = ak.best_site([{"id": "cape", "lat_deg": 28.57,
                          "min_azimuth_deg": 35.0, "max_azimuth_deg": 120.0}],
                        51.64)
    assert rows[0]["site"] == "cape" and close(rows[0]["az_deg"], 44.9627, 1e-4)


# ------------------------------------------------- review regressions (v2)

def test_kepler_long_hyperbolic_escapes():
    # item 1: 11.2-15 km/s escapes used to fail after 1-4.5 days
    worst = 0.0
    for v in (11.2, 12.0, 13.0, 15.0, 20.0, 40.0):
        for days in (0.5, 1.0, 2.0, 4.5, 30.0):
            r0, v0 = (6578.0, 0.0, 0.0), (0.0, v, 1.0)
            r, vv = ak.kepler(r0, v0, days * 86400)
            e0 = norm(v0) ** 2 / 2 - ak.MU_EARTH / norm(r0)
            e1 = norm(vv) ** 2 / 2 - ak.MU_EARTH / norm(r)
            h0, h1 = norm(cross(r0, v0)), norm(cross(r, vv))
            assert abs(e1 - e0) < 1e-10 * abs(e0), (v, days)
            assert abs(h1 - h0) < 1e-8 * h0, (v, days)   # 27e6 km: fp limit
            rb, _ = ak.kepler(r, vv, -days * 86400)
            worst = max(worst, norm(sub(rb, r0)))
    assert worst < 1e-3, worst


def test_kepler_escape_matches_rk4():
    r0, v0 = (6578.0, 0.0, 0.0), (0.0, 15.0, 1.0)
    T = 4.5 * 86400
    r, _ = ak.kepler(r0, v0, T)
    out = ak.propagate(ak.make_coast_deriv(j2=0.0), 0.0, list(r0) + list(v0),
                       T, dt=5.0)
    assert vclose(r, tuple(out["y"][:3]), 1e-3)


def test_propagate_rejects_bad_dt():
    d = ak.make_coast_deriv()
    for bad in (0.0, -1.0, float("nan"), float("inf")):
        try:
            ak.propagate(d, 0.0, [7000, 0, 0, 0, 7.5, 0], 10.0, dt=bad)
        except ValueError:
            continue
        raise AssertionError("dt=%r accepted" % bad)


def test_propagate_backwards():
    d = ak.make_coast_deriv(j2=0.0)
    y0 = [7000.0, 0.0, 0.0, 0.0, 7.5, 0.0]
    fwd = ak.propagate(d, 0.0, y0, 1000.0, dt=1.0)
    back = ak.propagate(d, 1000.0, fwd["y"], 0.0, dt=1.0)
    assert back["t"] == 0.0
    assert vclose(tuple(back["y"][:3]), tuple(y0[:3]), 1e-6)


def test_event_already_true_at_start():
    d = ak.make_coast_deriv()
    out = ak.propagate(d, 5.0, [7000, 0, 0, 0, 7.5, 0], 100.0, dt=1.0,
                       events=[("ok", lambda t, s: 1.0),
                               ("already", lambda t, s: 0.0)])
    assert out["event"] == "already" and out["at_start"] and out["t"] == 5.0


def test_earliest_event_wins_within_one_step():
    d = ak.make_coast_deriv()
    ev = [("late", lambda t, s: 5.3 - t), ("early", lambda t, s: 5.1 - t)]
    out = ak.propagate(d, 0.0, [7000, 0, 0, 0, 7.5, 0], 100.0, dt=1.0, events=ev)
    assert out["event"] == "early" and close(out["t"], 5.1, 1e-5)
    assert not out["at_start"]


def test_fuel_floor_without_burnout_event():
    # item 3: used to go to -41.6 kg and add ~23 km/s of fake delta-v
    isp, T, m0, mf = 300.0, 1.0e6, 1000.0, 100.0
    d = ak.make_powered_deriv(lambda t, s: (T, (1.0, 0.0, 0.0)), isp, mf,
                              mu=0.0, j2=0.0)
    ideal = isp * ak.G0 * math.log(m0 / mf)
    # coarse step: tanks stop exactly at dry mass, no fake delta-v. (This is
    # a 10:1 mass ratio burnt in 2.6 s, so a 0.5 s step has visible RK4
    # truncation error, ~0.15%, always on the low side.)
    out = ak.propagate(d, 0.0, [1e6, 0, 0, 0, 0, 0, m0], 10.0, dt=0.5)
    assert out["y"][6] == mf
    dv = out["y"][3] * 1000.0
    assert ideal * 0.997 < dv <= ideal + 1e-6, (dv, ideal)
    # fine step: converges to the rocket equation
    out = ak.propagate(d, 0.0, [1e6, 0, 0, 0, 0, 0, m0], 10.0, dt=0.005)
    assert out["y"][6] == mf
    assert abs(out["y"][3] * 1000.0 - ideal) < 0.02, out["y"][3] * 1000.0 - ideal
    # thrust_fn may keep asking for thrust: the engine still stays off
    assert d(0.0, out["y"])[6] == 0.0


def test_lambert_rejects_near_180_and_0():
    # item 4: 179.9999 deg used to miss by ~1-12 km silently
    for ang in (179.995, 179.9999, 180.0, 0.005, 360.0 - 0.005):
        a = math.radians(ang)
        r2 = (9000 * math.cos(a), 9000 * math.sin(a), 0.0)
        try:
            ak.lambert((7000.0, 0.0, 0.0), r2, 4000.0)
        except ValueError:
            continue
        raise AssertionError("accepted %.4f deg" % ang)
    for ang in (179.9, 179.0, 0.5):
        a = math.radians(ang)
        r2 = (9000 * math.cos(a), 9000 * math.sin(a), 0.0)
        v1, _ = ak.lambert((7000.0, 0.0, 0.0), r2, 4000.0)
        r_end, _ = ak.kepler((7000.0, 0.0, 0.0), v1, 4000.0)
        assert vclose(r_end, r2, 1e-3), ang


def test_lambert_polar_direction():
    r1, vnow = (7000.0, 0.0, 0.0), (0.0, 0.0, 7.5)   # polar orbit, h = -y
    href = cross(r1, vnow)
    sols = []
    for jitter in (1e-9, -1e-9):
        v1, _ = ak.lambert(r1, (0.0, jitter, 9000.0), 3000.0, h_ref=href)
        assert sum(a * b for a, b in zip(cross(r1, v1), href)) > 0
        sols.append(v1)
    assert vclose(sols[0], sols[1], 1e-6)              # no flip on jitter
    try:                                               # +z reference: ambiguous
        ak.lambert(r1, (0.0, 1e-9, 9000.0), 3000.0)
    except ValueError:
        pass
    else:
        raise AssertionError("ambiguous direction accepted")


def test_bad_inputs_raise_valueerror():
    th = lambda t, s: (1e6, (1.0, 0.0, 0.0))  # noqa: E731
    cases = [
        lambda: ak.inertial_azimuth_deg(28.5, -51.6),
        lambda: ak.launch_azimuth_deg(28.5, 200.0),
        lambda: ak.inertial_azimuth_deg(90.0, 90.0),
        lambda: ak.inertial_azimuth_deg(95.0, 90.0),
        lambda: ak.rotating_azimuth_deg(28.5, 51.6, -5.0),
        lambda: ak.launch_azimuth_deg(28.5, 51.6, "sideways"),
        lambda: ak.corridor_azimuth(28.5, 35.0, 120.0, 200.0),
        lambda: ak.best_site([("a", 28.5)], float("nan")),
        lambda: ak.inertial_azimuth_deg(float("nan"), 51.6),
        lambda: ak.kepler((0, 0, 0), (1, 0, 0), 10.0),
        lambda: ak.lambert((0, 0, 0), (7000, 0, 0), 100.0),
        lambda: ak.lambert((7000, 0, 0), (0, 7000, 0), -100.0),
        lambda: ak.elements((7000, 0, 0), (1, 0, 0)),
        lambda: ak.elements((7000, 0), (1, 0, 0)),
        lambda: ak.make_powered_deriv(th, 0.0, 100.0),
        lambda: ak.make_powered_deriv(th, 300.0, 0.0),
        lambda: ak.make_powered_deriv(lambda t, s: (1e6, (0, 0, 0)), 300.0,
                                      100.0)(0, [7000, 0, 0, 0, 0, 0, 500]),
        lambda: ak.make_powered_deriv(lambda t, s: (-1.0, (1, 0, 0)), 300.0,
                                      100.0)(0, [7000, 0, 0, 0, 0, 0, 500]),
        lambda: ak.propagate(ak.make_coast_deriv(), 0, [7000, 0, 0, 0, 7.5, 0],
                             10, record_every=0),
        lambda: ak.frange(1, 2, 0),
        lambda: ak.site_state(100.0, 0.0),
        lambda: ak.heading_vector((0.0, 0.0, 6378.0), 90.0, 0.0),
        lambda: ak.gravity_accel(0.0, 0.0, 0.0),
    ]
    for i, fn in enumerate(cases):
        try:
            fn()
        except ValueError:
            continue
        raise AssertionError("case %d did not raise ValueError" % i)


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("ok   ", name)
            except Exception as exc:  # noqa: BLE001
                fails += 1
                print("FAIL ", name, "->", repr(exc))
    sys.exit(1 if fails else 0)
