"""Local twin of the Space Race orbital_docking phase (Clohessy-Wiltshire,
0.5 s RK4) plus closed-form CW planning tools.

/docs/physics 4.3:
    x'' = 3 n^2 x + 2 n v_y + a_x        (x: radial, R-bar, up)
    y'' = -2 n v_x + a_y                 (y: along-track, V-bar)
    |a_x|, |a_y| <= 0.45 m/s^2, Isp_rcs = 290 s
    hard capture within 900 s: range_m <= 2.2, speed_ms <= 0.45 and
    cone_angle_deg = deg(atan2(|x|, -y)) <= 18 (approach along -Y V-bar).
The script returns {"thrust_x": -1..1, "thrust_y": -1..1}, scaled by
max_rcs_accel_ms2 in the Hill frame.

Where the docs are silent, this module makes these choices:
  * Default start: 300 m behind the target on -V-bar, at rest relative to it
    (x = 0, y = -300, v = 0). Orbit: Earth, 400 km (n = sqrt(mu / a^3)).
  * max_rcs_accel_ms2 defaults to the 0.45 m/s^2 cap; the acceleration per
    unit command is constant (it does not grow as RCS fuel burns).
    thrust_disp scales it (default 1.0).
  * RCS propellant: per-axis thrusters, mdot = m * (|a_x| + |a_y|) /
    (290 * g0); the vehicle mass (mass_t, incl. rcs_fuel_t) falls with it.
    With the tanks dry the commands do nothing; the flight continues and
    ends "rcs_fuel_out" unless it still captures.
  * The command is held for each 0.5 s step. Contact is checked at every
    step end and also at the closest approach inside the step (linear
    interpolation), so a fast pass cannot tunnel through the 2.2 m sphere.
  * Inside 2.2 m: capture if speed <= 0.45 and cone <= 18; else
    "collision" (speed > 0.45) or "missed_cone"; either ends the flight.
    No capture by t = 900 s -> "timeout_900s".
  * closing_speed_ms = -(x v_x + y v_y) / range (positive when closing).
  * Dispersions (none documented for docking): initial position/velocity
    offsets via the start state and thrust_disp.
"""
import math
import random
import sys

from .constants import BODIES, G0
from .flight2d import DT, load_vm_script

MAX_RCS_ACCEL = 0.45
ISP_RCS = 290.0
CAPTURE_RANGE_M = 2.2
CAPTURE_SPEED_MS = 0.45
CAPTURE_CONE_DEG = 18.0
CAPTURE_TIME_S = 900.0
DEFAULT_START = (0.0, -300.0, 0.0, 0.0)

__all__ = ["fly_docking", "sweep_docking", "mean_motion", "cw_deriv",
           "cw_rk4_step", "cw_state", "cw_stm", "cw_targeting",
           "cone_angle_deg", "docking_cases"]


# ---------------------------------------------------------------- CW math

def mean_motion(alt_m=400e3, body="earth"):
    """n = sqrt(mu / a^3) rad/s for a circular orbit at alt_m."""
    b = BODIES[body]
    a = b["radius_km"] * 1000.0 + alt_m
    return math.sqrt(b["mu"] * 1e9 / a ** 3)


def cone_angle_deg(x, y):
    """cone_angle_deg = deg(atan2(|x|, -y)) (0 on -V-bar, 180 on +V-bar)."""
    return math.degrees(math.atan2(abs(x), -y))


def cw_deriv(s, n, ax=0.0, ay=0.0):
    """d/dt [x, y, vx, vy] for the CW equations above."""
    x, y, vx, vy = s
    return [vx, vy, 3.0 * n * n * x + 2.0 * n * vy + ax, -2.0 * n * vx + ay]


def cw_rk4_step(s, n, ax=0.0, ay=0.0, dt=DT):
    k1 = cw_deriv(s, n, ax, ay)
    k2 = cw_deriv([a + 0.5 * dt * b for a, b in zip(s, k1)], n, ax, ay)
    k3 = cw_deriv([a + 0.5 * dt * b for a, b in zip(s, k2)], n, ax, ay)
    k4 = cw_deriv([a + dt * b for a, b in zip(s, k3)], n, ax, ay)
    return [a + dt / 6.0 * (b + 2 * c + 2 * d + e)
            for a, b, c, d, e in zip(s, k1, k2, k3, k4)]


def cw_stm(n, t):
    """4x4 closed-form CW state-transition matrix for [x, y, vx, vy]
    (x radial, y along-track), unforced."""
    s, c = math.sin(n * t), math.cos(n * t)
    nt = n * t
    return [[4.0 - 3.0 * c, 0.0, s / n, 2.0 * (1.0 - c) / n],
            [6.0 * (s - nt), 1.0, -2.0 * (1.0 - c) / n, (4.0 * s - 3.0 * nt) / n],
            [3.0 * n * s, 0.0, c, 2.0 * s],
            [-6.0 * n * (1.0 - c), 0.0, -2.0 * s, 4.0 * c - 3.0]]


def cw_state(s0, n, t):
    """Closed-form unforced CW state at time t from s0 = [x, y, vx, vy]."""
    phi = cw_stm(n, t)
    return [sum(phi[i][j] * s0[j] for j in range(4)) for i in range(4)]


def cw_targeting(s0, target_xy, n, t):
    """Two-impulse CW transfer: the velocity needed now to coast from
    s0 = [x, y, vx, vy] to target_xy = (x, y) in t seconds.
    Returns (dv1 [dvx, dvy], v_arrival [vx, vy], dv_total magnitude of the
    first burn plus the burn that nulls the arrival velocity)."""
    phi = cw_stm(n, t)
    rr = [[phi[0][0], phi[0][1]], [phi[1][0], phi[1][1]]]
    rv = [[phi[0][2], phi[0][3]], [phi[1][2], phi[1][3]]]
    det = rv[0][0] * rv[1][1] - rv[0][1] * rv[1][0]
    if abs(det) < 1e-12:
        raise ValueError("CW targeting is singular for this transfer time")
    bx = target_xy[0] - (rr[0][0] * s0[0] + rr[0][1] * s0[1])
    by = target_xy[1] - (rr[1][0] * s0[0] + rr[1][1] * s0[1])
    v1 = [(rv[1][1] * bx - rv[0][1] * by) / det,
          (-rv[1][0] * bx + rv[0][0] * by) / det]
    sf = cw_state([s0[0], s0[1], v1[0], v1[1]], n, t)
    dv1 = [v1[0] - s0[2], v1[1] - s0[3]]
    total = math.hypot(dv1[0], dv1[1]) + math.hypot(sf[2], sf[3])
    return dv1, [sf[2], sf[3]], total


# ---------------------------------------------------------------- twin

def _telem(t, s, n, mass_kg, fuel_kg, a_max, body):
    x, y, vx, vy = s
    rng = math.hypot(x, y)
    return {
        "phase": "orbital_docking", "body_id": body, "t": t,
        "rel_x_m": x, "rel_y_m": y, "rel_vx_ms": vx, "rel_vy_ms": vy,
        "range_m": rng, "speed_ms": math.hypot(vx, vy),
        "closing_speed_ms": (-(x * vx + y * vy) / rng) if rng > 1e-9 else 0.0,
        "cone_angle_deg": cone_angle_deg(x, y), "mean_motion_rad_s": n,
        "max_rcs_accel_ms2": a_max, "rcs_fuel_t": fuel_kg / 1000.0,
        "mass_t": mass_kg / 1000.0,
    }


def _validate_cmd(cmd):
    if not isinstance(cmd, dict):
        return None, "step() must return a dict, got %r" % (cmd,)
    try:
        tx = float(cmd.get("thrust_x", 0.0))
        ty = float(cmd.get("thrust_y", 0.0))
    except (TypeError, ValueError):
        return None, "thrust_x/thrust_y must be numbers"
    if tx != tx or ty != ty:
        return None, "thrust_x/thrust_y is NaN"
    if not (-1.0 <= tx <= 1.0 and -1.0 <= ty <= 1.0):
        return None, "thrust_x/thrust_y (%r, %r) outside -1..1" % (tx, ty)
    return (tx, ty), None


def _contact(s0, s1):
    """Closest point to the target on the segment s0 -> s1 (positions and
    velocities interpolated linearly). Returns the interpolated state."""
    dx, dy = s1[0] - s0[0], s1[1] - s0[1]
    d2 = dx * dx + dy * dy
    f = 1.0
    if d2 > 1e-12:
        f = min(1.0, max(0.0, -(s0[0] * dx + s0[1] * dy) / d2))
    return [a + f * (b - a) for a, b in zip(s0, s1)]


def fly_docking(step, start=DEFAULT_START, alt_m=400e3, body="earth",
                n=None, mass_t=10.0, rcs_fuel_t=0.15,
                max_rcs_accel_ms2=MAX_RCS_ACCEL, thrust_disp=1.0,
                max_time_s=CAPTURE_TIME_S, record_every=None,
                count_ops=False):
    """Fly an orbital_docking `step` (function, path or source).

    start      (x, y, vx, vy) m, m/s in the Hill frame (target at origin)
    n          mean motion rad/s (default from alt_m / body)
    mass_t     chaser mass incl. rcs_fuel_t

    Returns a dict: outcome ("captured" | "collision" | "missed_cone" |
    "timeout_900s" | "rcs_fuel_out" | "script_error"), t, rcs_fuel_used_t,
    delta_v_ms, final state (x, y, vx, vy, range_m, speed_ms,
    cone_angle_deg), min_range_m, warnings, error, history, max_ops_step.
    """
    if isinstance(step, str):
        step = load_vm_script(step)
    if n is None:
        n = mean_motion(alt_m, body)
    if not 0.0 < max_rcs_accel_ms2 <= MAX_RCS_ACCEL + 1e-12:
        raise ValueError("max_rcs_accel_ms2 must be in (0, 0.45]")
    if rcs_fuel_t < 0 or mass_t <= rcs_fuel_t:
        raise ValueError("need 0 <= rcs_fuel_t < mass_t")
    s = [float(v) for v in start]
    m = mass_t * 1000.0
    fuel = rcs_fuel_t * 1000.0
    a_eff = max_rcs_accel_ms2 * thrust_disp
    t = 0.0
    mem = {}
    res = {"outcome": "timeout_900s", "warnings": [], "error": None,
           "history": [], "max_ops_step": 0, "delta_v_ms": 0.0,
           "min_range_m": math.hypot(s[0], s[1]), "n": n}

    def finish(outcome, st=None):
        st = st or s
        rng = math.hypot(st[0], st[1])
        res.update(outcome=outcome, t=t, x=st[0], y=st[1], vx=st[2],
                   vy=st[3], range_m=rng, speed_ms=math.hypot(st[2], st[3]),
                   cone_angle_deg=cone_angle_deg(st[0], st[1]),
                   rcs_fuel_used_t=rcs_fuel_t - fuel / 1000.0,
                   rcs_fuel_left_t=fuel / 1000.0, mass_t=m / 1000.0)
        return res

    def judge(st):
        if math.hypot(st[0], st[1]) > CAPTURE_RANGE_M:
            return None
        if math.hypot(st[2], st[3]) > CAPTURE_SPEED_MS:
            return "collision"
        if cone_angle_deg(st[0], st[1]) > CAPTURE_CONE_DEG:
            return "missed_cone"
        return "captured"

    out = judge(s)
    if out:
        return finish(out)
    k = 0
    while t < max_time_s - 1e-9:
        telem = _telem(t, s, n, m, fuel, max_rcs_accel_ms2, body)
        ops = [0]
        if count_ops:
            def tracer(frame, event, arg):
                if event == "line":
                    ops[0] += 1
                return tracer
            sys.settrace(tracer)
        try:
            raw = step(telem, mem)
        except Exception as exc:  # noqa: BLE001
            res["error"] = "%s: %s" % (type(exc).__name__, exc)
            return finish("script_error")
        finally:
            if count_ops:
                sys.settrace(None)
        res["max_ops_step"] = max(res["max_ops_step"], ops[0])
        cmd, err = _validate_cmd(raw)
        if err:
            res["error"] = err
            return finish("script_error")
        ax, ay = cmd[0] * a_eff, cmd[1] * a_eff
        if fuel <= 0.0:
            ax = ay = 0.0
        else:
            need = m * (abs(ax) + abs(ay)) / (ISP_RCS * G0) * DT
            if need > fuel:             # last drops: partial impulse
                f = fuel / need
                ax, ay = ax * f, ay * f
                need = fuel
            dm = need
            res["delta_v_ms"] += (abs(ax) + abs(ay)) * DT
            fuel -= dm
            m -= dm
            if fuel < 1e-9:
                fuel = 0.0
        s0 = s
        s = cw_rk4_step(s0, n, ax, ay)
        t += DT
        k += 1
        if record_every and k % record_every == 0:
            res["history"].append(dict(telem, thrust_x=cmd[0],
                                       thrust_y=cmd[1]))
        c = _contact(s0, s)
        res["min_range_m"] = min(res["min_range_m"], math.hypot(c[0], c[1]))
        out = judge(s) or judge(c)
        if out:
            return finish(out, s if judge(s) else c)
    return finish("rcs_fuel_out" if fuel <= 0.0 else "timeout_900s")


def docking_cases(n_cases, seed=1, base=DEFAULT_START, pos_m=15.0,
                  vel_ms=0.05):
    """n_cases start-state / thrust dispersions around `base`:
    {"start": (x, y, vx, vy), "thrust_disp": 0.99..1.01}."""
    rng = random.Random(seed)
    out = []
    for _ in range(n_cases):
        st = (base[0] + rng.uniform(-pos_m, pos_m),
              base[1] + rng.uniform(-pos_m, pos_m),
              base[2] + rng.uniform(-vel_ms, vel_ms),
              base[3] + rng.uniform(-vel_ms, vel_ms))
        out.append({"start": st, "thrust_disp": rng.uniform(0.99, 1.01)})
    return out


def sweep_docking(step, cases, **kw):
    """Fly every case; returns (captured_count, results)."""
    if isinstance(step, str):
        step = load_vm_script(step)
    results = []
    for c in cases:
        args = dict(kw)
        args.update(c)
        results.append(fly_docking(step, **args))
    return sum(1 for r in results if r["outcome"] == "captured"), results
