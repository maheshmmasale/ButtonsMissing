"""Lambert solver and transfer-time sweep.

The server needs an explicit `tof_hours` for transfers. Use `lambert` to get
the departure/arrival velocities for one time of flight, and `sweep_tof` to
pick the time of flight that minimises delta-v.

Method: universal variables (Bate, Mueller & White; Curtis, Algorithm 5.2),
solved by bisection on z. Bisection is slower than Newton but never diverges,
which matters more in an unattended loop. Zero-revolution transfers only.

Known limit: transfer angles within 0.01 deg of 0 or 180 (e.g. a textbook
Hohmann) have no well-defined plane, so the solver raises. Shift the arrival
time or target by a degree or so; the delta-v cost is negligible.
"""
import math

from .constants import MU_EARTH
from .check import finite, positive, vec3
from .kepler import stumpff_c, stumpff_s, kepler
from .vec import sub, scale, dot, cross, norm


def lambert(r1, r2, tof_s, mu=MU_EARTH, prograde=True, h_ref=None,
            min_angle_deg=0.01, check=True, tol=1e-10, max_iter=200):
    """Return (v1, v2) in km/s for a transfer from r1 to r2 (km) taking
    tof_s seconds.

    Direction: prograde=True means the transfer's angular momentum points the
    same way as h_ref (default +z, i.e. counter-clockwise seen from the north).
    For inclined or polar planes, pass h_ref = cross(r, v) of the orbit you
    are leaving, so "prograde" means "same direction as we're already going".
    If the transfer plane is perpendicular to h_ref the direction is
    ambiguous and ValueError is raised.

    Transfers within min_angle_deg of 0 or 180 deg are rejected: there the
    plane is (nearly) undefined and the solution is numerically unreliable.

    check=True propagates the answer with kepler() and raises ValueError if
    it misses r2 by more than max(1 m, 1e-7 * |r2|).
    """
    r1 = vec3(r1, "r1", nonzero=True)
    r2 = vec3(r2, "r2", nonzero=True)
    tof_s = positive(tof_s, "tof_s")
    mu = positive(mu, "mu")
    min_angle_deg = finite(min_angle_deg, "min_angle_deg")
    if h_ref is None:
        h_ref = (0.0, 0.0, 1.0)
    h_ref = vec3(h_ref, "h_ref", nonzero=True)

    R1 = norm(r1)
    R2 = norm(r2)
    c12 = cross(r1, r2)
    C12 = norm(c12)
    # atan2 keeps full precision near 0 and 180 deg, unlike acos
    short = math.atan2(C12, dot(r1, r2))          # in [0, pi]
    gap = math.radians(min_angle_deg)
    if short < gap or math.pi - short < gap:
        raise ValueError(
            "transfer angle is %.6f deg, within %.4g deg of %s: the transfer "
            "plane is undefined or ill-conditioned. Shift the arrival time or "
            "target by ~1 deg." % (math.degrees(short), min_angle_deg,
                                   "0" if short < gap else "180"))
    align = dot(c12, h_ref) / (C12 * norm(h_ref))
    if abs(align) < 1e-6:
        raise ValueError(
            "transfer plane is perpendicular to h_ref, so prograde/retrograde "
            "is ambiguous; pass h_ref = cross(r, v) of the current orbit")
    if (align > 0) == bool(prograde):
        dth = short
    else:
        dth = 2.0 * math.pi - short

    A = math.sin(dth) * math.sqrt(R1 * R2 / (1.0 - math.cos(dth)))
    smu = math.sqrt(mu)

    def y_of(z):
        return R1 + R2 + A * (z * stumpff_s(z) - 1.0) / math.sqrt(stumpff_c(z))

    def t_of(z):
        y = y_of(z)
        if y < 0:
            return None
        C = stumpff_c(z)
        S = stumpff_s(z)
        x = math.sqrt(y / C)
        return (x ** 3 * S + A * math.sqrt(y)) / smu

    # Time of flight increases monotonically with z on (-inf, 4*pi^2).
    # t -> infinity as z -> 4*pi^2, but C(z) underflows if we start too close,
    # so creep toward the limit only as far as the requested time needs.
    zmax = 4.0 * math.pi ** 2
    gap = 1e-2
    hi = zmax - gap
    while True:
        t_hi = t_of(hi)
        if t_hi is not None and t_hi >= tof_s:
            break
        gap *= 0.1
        if gap < 1e-10:
            raise ValueError("time of flight too long for a zero-rev transfer")
        hi = zmax - gap
    lo = -4.0 * math.pi ** 2
    while True:
        t_lo = t_of(lo)
        if t_lo is None or t_lo < tof_s:
            break
        lo *= 2.0
        if lo < -1e9:
            raise ValueError("could not bracket a solution (time of flight "
                             "too short?)")

    z = 0.5 * (lo + hi)
    for _ in range(max_iter):
        z = 0.5 * (lo + hi)
        t = t_of(z)
        if t is None or t < tof_s:
            lo = z
        else:
            hi = z
        if t is not None and abs(t - tof_s) <= tol * tof_s:
            break
        if hi - lo < 1e-14 * max(1.0, abs(z)):
            break

    y = y_of(z)
    f = 1.0 - y / R1
    g = A * math.sqrt(y / mu)
    gdot = 1.0 - y / R2
    v1 = scale(sub(r2, scale(r1, f)), 1.0 / g)
    v2 = scale(sub(scale(r2, gdot), r1), 1.0 / g)
    if check:
        r_end, _ = kepler(r1, v1, tof_s, mu=mu)
        miss = norm(sub(r_end, r2))
        if miss > max(1e-3, 1e-7 * R2):
            raise ValueError("lambert solution misses the target by %.3g km; "
                             "geometry is ill-conditioned" % miss)
    return v1, v2


def sweep_tof(r1, v1_now, target_state_at, tof_hours, mu=MU_EARTH,
              rendezvous=True, prograde=True):
    """Find the time of flight that minimises delta-v.

    r1, v1_now      : your state now (km, km/s)
    target_state_at : function(t_s_after_departure) -> (r2, v2_target). Use
                      kepler.kepler(...) on the target's current state, or a
                      telemetry-based ephemeris.
    tof_hours       : iterable of candidate times of flight, in hours
    rendezvous      : if True, the cost includes matching the target's velocity
                      on arrival; if False, departure burn only (flyby/impact).
    prograde        : relative to your current orbit's angular momentum
                      cross(r1, v1_now), so it works for inclined and polar
                      orbits. Candidates that lambert rejects (near 0/180 deg,
                      ambiguous direction, failed or non-converging check)
                      are skipped.

    Returns (best, table). best is a dict with tof_hours, dv1, dv2, dv_total
    (km/s), and the burn vector dv1_vec. table lists every candidate that
    solved, so the strategic agent can log why it picked one.
    """
    r1 = vec3(r1, "r1", nonzero=True)
    v1_now = vec3(v1_now, "v1_now")
    h_ref = cross(r1, v1_now)
    if norm(h_ref) == 0.0:
        h_ref = None          # radial or at rest: fall back to +z
    table = []
    best = None
    for th in tof_hours:
        th = positive(th, "tof_hours entry")
        ts = th * 3600.0
        r2, v2t = target_state_at(ts)
        try:
            v1, v2 = lambert(r1, r2, ts, mu=mu, prograde=prograde,
                             h_ref=h_ref)
        except (ValueError, RuntimeError):   # RuntimeError: kepler check
            continue
        dv1_vec = sub(v1, v1_now)
        dv1 = norm(dv1_vec)
        dv2 = norm(sub(v2t, v2)) if rendezvous else 0.0
        row = {"tof_hours": th, "dv1": dv1, "dv2": dv2, "dv_total": dv1 + dv2,
               "dv1_vec": dv1_vec, "v1": v1, "v2": v2}
        table.append(row)
        if best is None or row["dv_total"] < best["dv_total"]:
            best = row
    if best is None:
        raise ValueError("no candidate time of flight produced a solution")
    return best, table


def frange(start, stop, step):
    """Inclusive float range, for building tof_hours grids."""
    start = finite(start, "start")
    stop = finite(stop, "stop")
    step = positive(step, "step")
    if stop < start:
        raise ValueError("stop must be >= start")
    out = []
    n = int(math.floor((stop - start) / step + 1e-9))
    for k in range(n + 1):
        out.append(start + k * step)
    return out
