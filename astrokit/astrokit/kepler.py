"""Two-body Kepler propagation (universal variables) and orbital elements.

Cheap and exact for two-body motion, so use it for target ephemerides inside
transfer sweeps, and for "where will this asset be in N ticks" questions.
Use rk4.py when you need J2, thrust or drag.
"""
import math

from .check import finite, positive, vec3
from .constants import MU_EARTH
from .vec import add, scale, dot, cross, norm


def stumpff_c(z):
    if z > 1e-8:
        return (1.0 - math.cos(math.sqrt(z))) / z
    if z < -1e-8:
        return (math.cosh(math.sqrt(-z)) - 1.0) / (-z)
    return 0.5 - z / 24.0 + z * z / 720.0


def stumpff_s(z):
    if z > 1e-8:
        sz = math.sqrt(z)
        return (sz - math.sin(sz)) / (sz ** 3)
    if z < -1e-8:
        sz = math.sqrt(-z)
        return (math.sinh(sz) - sz) / (sz ** 3)
    return 1.0 / 6.0 - z / 120.0 + z * z / 5040.0


def _kepler_residual(chi, R0, vr0, alpha, smu, dt):
    """F(chi) and dF/dchi for the universal Kepler equation. dF/dchi equals
    the radius r(chi) > 0, so F increases monotonically with chi. Overflow
    (huge hyperbolic arguments) is reported as +/-inf, which is still the
    right sign for bracketing."""
    z = alpha * chi * chi
    if z < -4.0e5:                       # sqrt(-z) > ~632, cosh would overflow
        return (math.inf if chi > 0 else -math.inf), math.inf
    try:
        C = stumpff_c(z)
        S = stumpff_s(z)
        chi2 = chi * chi
        F = (R0 * vr0 / smu * chi2 * C + (1.0 - alpha * R0) * chi2 * chi * S
             + R0 * chi - smu * dt)
        dF = (R0 * vr0 / smu * chi * (1.0 - alpha * chi2 * S)
              + (1.0 - alpha * R0) * chi2 * C + R0)
    except OverflowError:
        return (math.inf if chi > 0 else -math.inf), math.inf
    if not math.isfinite(F):
        return (math.inf if chi > 0 else -math.inf), math.inf
    return F, dF


def _initial_chi(R0, V0, rdotv, alpha, smu, mu, dt):
    if alpha > 1e-12:                                   # ellipse
        return smu * dt * alpha
    if alpha < -1e-12:                                  # hyperbola (Vallado)
        a = 1.0 / alpha
        sgn = 1.0 if dt > 0 else -1.0
        num = -2.0 * mu * alpha * dt
        den = rdotv + sgn * math.sqrt(-mu * a) * (1.0 - R0 * alpha)
        if den != 0.0 and num / den > 0.0:
            return sgn * math.sqrt(-a) * math.log(num / den)
    return smu * dt / R0                                # parabola / fallback


def kepler(r0, v0, dt, mu=MU_EARTH, tol=1e-12, max_iter=200):
    """Propagate state (r0 km, v0 km/s) by dt seconds (negative = backwards).
    Works for elliptic, parabolic and hyperbolic orbits. Returns (r, v).

    Newton's method on the universal anomaly, kept inside a bracket that
    always contains the root, so it cannot diverge or overflow on long
    escape trajectories."""
    r0 = vec3(r0, "r0", nonzero=True)
    v0 = vec3(v0, "v0")
    dt = finite(dt, "dt")
    mu = positive(mu, "mu")
    if dt == 0.0:
        return r0, v0
    R0 = norm(r0)
    V0 = norm(v0)
    rdotv = dot(r0, v0)
    vr0 = rdotv / R0
    alpha = 2.0 / R0 - V0 * V0 / mu
    smu = math.sqrt(mu)

    def resid(c):
        return _kepler_residual(c, R0, vr0, alpha, smu, dt)

    # Bracket: F(0) = -sqrt(mu)*dt, so the root is on the side of sign(dt).
    guess = _initial_chi(R0, V0, rdotv, alpha, smu, mu, dt)
    if not math.isfinite(guess) or guess == 0.0 or (guess > 0) != (dt > 0):
        guess = smu * dt / R0
    if dt > 0:
        lo, hi = 0.0, guess
        for _ in range(400):
            if resid(hi)[0] >= 0.0:
                break
            lo, hi = hi, hi * 2.0
        else:
            raise RuntimeError("kepler: could not bracket the solution")
    else:
        lo, hi = guess, 0.0
        for _ in range(400):
            if resid(lo)[0] <= 0.0:
                break
            lo, hi = lo * 2.0, lo
        else:
            raise RuntimeError("kepler: could not bracket the solution")

    chi = guess if lo < guess < hi else 0.5 * (lo + hi)
    converged = False
    for _ in range(max_iter):
        F, dF = resid(chi)
        if F == 0.0:
            converged = True
            break
        if F < 0.0:
            lo = chi
        else:
            hi = chi
        nxt = chi - F / dF if math.isfinite(F) and dF > 0.0 else None
        if nxt is None or not (lo < nxt < hi):
            nxt = 0.5 * (lo + hi)             # bisection fallback
        if abs(nxt - chi) <= tol * max(1.0, abs(chi)):
            chi = nxt
            converged = True
            break
        chi = nxt
        if hi - lo <= 1e-15 * max(1.0, abs(chi)):
            converged = True
            break
    if not converged:
        raise RuntimeError("kepler: universal anomaly did not converge")

    z = alpha * chi * chi
    C = stumpff_c(z)
    S = stumpff_s(z)
    f = 1.0 - chi * chi / R0 * C
    g = dt - chi ** 3 * S / smu
    r = add(scale(r0, f), scale(v0, g))
    R = norm(r)
    fdot = smu / (R * R0) * (alpha * chi ** 3 * S - chi)
    gdot = 1.0 - chi * chi / R * C
    v = add(scale(r0, fdot), scale(v0, gdot))
    return r, v


def elements(r, v, mu=MU_EARTH):
    """Classical elements from a state vector. Angles in degrees, distances in
    km. Includes periapsis/apoapsis radii (ra = inf for open orbits) and
    specific energy, which are what you need to judge "did we make orbit".

    Raises ValueError for a zero position or a purely radial trajectory
    (zero angular momentum), where the elements are undefined."""
    r = vec3(r, "r", nonzero=True)
    v = vec3(v, "v")
    mu = positive(mu, "mu")
    R = norm(r)
    V = norm(v)
    h = cross(r, v)
    H = norm(h)
    if H <= 1e-12 * R * max(V, 1e-12):
        raise ValueError("elements undefined: trajectory is radial (zero "
                         "angular momentum)")
    energy = V * V / 2.0 - mu / R
    evec = scale(add(scale(r, V * V - mu / R), scale(v, -dot(r, v))), 1.0 / mu)
    e = norm(evec)
    inc = math.degrees(math.acos(max(-1.0, min(1.0, h[2] / H))))
    nvec = (-h[1], h[0], 0.0)
    N = norm(nvec)
    if N > 1e-12:
        raan = math.degrees(math.acos(max(-1.0, min(1.0, nvec[0] / N))))
        if nvec[1] < 0:
            raan = 360.0 - raan
    else:
        raan = 0.0
    if N > 1e-12 and e > 1e-10:
        argp = math.degrees(math.acos(max(-1.0, min(1.0, dot(nvec, evec) / (N * e)))))
        if evec[2] < 0:
            argp = 360.0 - argp
    else:
        argp = 0.0
    if e > 1e-10:
        nu = math.degrees(math.acos(max(-1.0, min(1.0, dot(evec, r) / (e * R)))))
        if dot(r, v) < 0:
            nu = 360.0 - nu
    else:
        nu = 0.0
    p = H * H / mu
    rp = p / (1.0 + e)
    if e < 1.0:
        a = -mu / (2.0 * energy)
        ra = p / (1.0 - e)
        period = 2.0 * math.pi * math.sqrt(a ** 3 / mu)
    else:
        a = -mu / (2.0 * energy) if energy != 0 else float("inf")
        ra = float("inf")
        period = float("inf")
    return {"a": a, "e": e, "i": inc, "raan": raan, "argp": argp, "nu": nu,
            "rp": rp, "ra": ra, "p": p, "energy": energy, "period_s": period,
            "h": H}


def circular_state(radius_km, theta0_deg, t_s, inc_deg=0.0, raan_deg=0.0,
                   mu=MU_EARTH):
    """State on a circular orbit at time t_s, starting at argument of latitude
    theta0_deg. Handy as a target ephemeris in tests and quick planning."""
    radius_km = positive(radius_km, "radius_km")
    mu = positive(mu, "mu")
    n = math.sqrt(mu / radius_km ** 3)
    u = math.radians(theta0_deg) + n * t_s
    i = math.radians(inc_deg)
    O = math.radians(raan_deg)
    # position/velocity in perifocal-like frame, then rotate by i and RAAN
    px, py = radius_km * math.cos(u), radius_km * math.sin(u)
    vs = math.sqrt(mu / radius_km)
    vx, vy = -vs * math.sin(u), vs * math.cos(u)

    def rot(x, y):
        # rotate (x, y, 0) by inclination about x, then RAAN about z
        x1, y1, z1 = x, y * math.cos(i), y * math.sin(i)
        return (x1 * math.cos(O) - y1 * math.sin(O),
                x1 * math.sin(O) + y1 * math.cos(O), z1)

    return rot(px, py), rot(vx, vy)
