"""Fixed-step RK4 propagator with event detection, plus force models.

Meant as the local "qualify before you pay for HITL" simulator. The state is
a flat list so the same integrator runs coast (6 states) and powered flight
(7 states: position, velocity, mass).

Units: km, km/s, kg, N, seconds. The inertial frame is Earth-centred with +z
along the spin axis; at t=0 the prime meridian lies on +x.

Speed: about 10k RK4 steps per 0.03 s on the build machine. A 0.5 s step is
fine for ascent and landing. For long coasts use a 10-60 s step, or
kepler.kepler (exact, no J2).
"""
import math

from .check import finite, positive, vec3
from .constants import (MU_EARTH, R_EARTH, J2_EARTH, OMEGA_EARTH, G0,
                        RHO0, SCALE_HEIGHT)


def rk4_step(deriv, t, y, h):
    k1 = deriv(t, y)
    y2 = [yi + 0.5 * h * ki for yi, ki in zip(y, k1)]
    k2 = deriv(t + 0.5 * h, y2)
    y3 = [yi + 0.5 * h * ki for yi, ki in zip(y, k2)]
    k3 = deriv(t + 0.5 * h, y3)
    y4 = [yi + h * ki for yi, ki in zip(y, k3)]
    k4 = deriv(t + h, y4)
    return [yi + h / 6.0 * (a + 2.0 * b + 2.0 * c + d)
            for yi, a, b, c, d in zip(y, k1, k2, k3, k4)]


def gravity_accel(x, y, z, mu=MU_EARTH, re=R_EARTH, j2=J2_EARTH):
    """Point mass + J2 acceleration, km/s^2."""
    r2 = x * x + y * y + z * z
    if r2 == 0.0:
        raise ValueError("gravity undefined at the centre of the body (r = 0)")
    r = math.sqrt(r2)
    r3 = r2 * r
    ax = -mu * x / r3
    ay = -mu * y / r3
    az = -mu * z / r3
    if j2:
        k = 1.5 * j2 * mu * re * re / (r2 * r3)
        zz = 5.0 * z * z / r2
        ax -= k * x * (1.0 - zz)
        ay -= k * y * (1.0 - zz)
        az -= k * z * (3.0 - zz)
    return ax, ay, az


def make_coast_deriv(mu=MU_EARTH, re=R_EARTH, j2=J2_EARTH, extra_accel=None):
    """6-state derivative. extra_accel(t, y) -> (ax, ay, az) km/s^2 lets you
    add third bodies, solar pressure, etc."""
    mu = finite(mu, "mu")
    if mu < 0:
        raise ValueError("mu must be >= 0")
    re = positive(re, "re")
    j2 = finite(j2, "j2")

    def deriv(t, s):
        ax, ay, az = gravity_accel(s[0], s[1], s[2], mu, re, j2)
        if extra_accel is not None:
            ex = extra_accel(t, s)
            ax += ex[0]
            ay += ex[1]
            az += ex[2]
        return [s[3], s[4], s[5], ax, ay, az]
    return deriv


def exp_density(alt_km, rho0=RHO0, h_scale=SCALE_HEIGHT):
    """Exponential atmosphere, kg/m^3. Placeholder for the sim's model."""
    if alt_km > 1000.0:
        return 0.0
    return rho0 * math.exp(-alt_km / h_scale)


def make_powered_deriv(thrust_fn, isp_s, dry_mass_kg, cd_area_m2=0.0,
                       mu=MU_EARTH, re=R_EARTH, j2=J2_EARTH,
                       omega=OMEGA_EARTH, density=exp_density):
    """7-state derivative [x, y, z, vx, vy, vz, m] for ascent and landing.

    thrust_fn(t, s) -> (thrust_N, (ux, uy, uz)) with a direction in the
    inertial frame (it is normalised for you). Return thrust 0 to coast.
    This is where you test the guidance logic you'll upload to the VM.
    isp_s        : specific impulse, seconds (mass flow = T / (Isp * g0))
    dry_mass_kg  : mass with empty tanks. At or below it the engine produces
                   no thrust and burns nothing, whatever thrust_fn asks for.
                   propagate() also stops the mass exactly at this value
                   (see `mass_floor`), so fuel can't go negative and add
                   fake delta-v.
    cd_area_m2   : drag coefficient x reference area; 0 disables drag. Drag
                   uses velocity relative to an atmosphere that co-rotates
                   with the Earth.
    """
    isp_s = positive(isp_s, "isp_s")
    dry_mass_kg = positive(dry_mass_kg, "dry_mass_kg")
    cd_area_m2 = finite(cd_area_m2, "cd_area_m2")
    if cd_area_m2 < 0:
        raise ValueError("cd_area_m2 must be >= 0")
    mu = finite(mu, "mu")
    if mu < 0:
        raise ValueError("mu must be >= 0")
    ve = isp_s * G0                      # exhaust velocity, m/s

    def deriv(t, s):
        x, y, z, vx, vy, vz, m = s
        ax, ay, az = gravity_accel(x, y, z, mu, re, j2)
        mdot = 0.0
        if m > dry_mass_kg:
            T, u = thrust_fn(t, s)
            if T != T or T < 0.0 or T == math.inf:
                raise ValueError("thrust_fn returned invalid thrust %r" % T)
            if T > 0.0:
                un = math.sqrt(u[0] * u[0] + u[1] * u[1] + u[2] * u[2])
                if un == 0.0 or un != un:
                    raise ValueError("thrust_fn returned thrust with no "
                                     "direction")
                a_t = T / m / 1000.0 / un      # N/kg = m/s^2 -> km/s^2
                ax += a_t * u[0]
                ay += a_t * u[1]
                az += a_t * u[2]
                mdot = -T / ve
        if cd_area_m2 > 0.0:
            r = math.sqrt(x * x + y * y + z * z)
            rho = density(r - re)
            if rho > 0.0:
                # velocity relative to the co-rotating air, m/s
                wx = (vx + omega * y) * 1000.0
                wy = (vy - omega * x) * 1000.0
                wz = vz * 1000.0
                w = math.sqrt(wx * wx + wy * wy + wz * wz)
                k = -0.5 * rho * cd_area_m2 * w / m / 1000.0
                ax += k * wx
                ay += k * wy
                az += k * wz
        return [vx, vy, vz, ax, ay, az, mdot]

    deriv.mass_floor = (6, dry_mass_kg)
    return deriv


def _bisect_step(deriv, t, y, h, inside, tol):
    """Bisect a step on which `inside(t, y)` holds at 0 and fails at h.
    Returns (lo, y_lo, hi, y_hi): the last sub-step where it still holds
    and the first where it fails, at most tol apart."""
    lo, hi = 0.0, h
    y_lo, y_hi = list(y), None
    while abs(hi - lo) > tol:
        mid = 0.5 * (lo + hi)
        y_mid = rk4_step(deriv, t, y, mid)
        if inside(t + mid, y_mid):
            lo, y_lo = mid, y_mid
        else:
            hi, y_hi = mid, y_mid
    if y_hi is None:
        y_hi = rk4_step(deriv, t, y, hi)
    return lo, y_lo, hi, y_hi


def propagate(deriv, t0, y0, t_end, dt=0.5, events=None, record_every=None,
              event_tol=1e-6):
    """Integrate from t0 to t_end (forwards or backwards) with step |dt|.

    events: list of (name, g) where g(t, y) -> float. An event fires when g
    goes from > 0 to <= 0. Its time is refined by bisection to event_tol
    seconds. If several fire inside one step, the earliest in time wins
    (ties go to the first in the list). If g <= 0 already at t0, the call
    returns at once with that event and at_start=True. Examples:
        ("impact", lambda t, s: norm(s[:3]) - R_EARTH)
        ("apoapsis", lambda t, s: dot(s[:3], s[3:6]))
    record_every: keep every n-th step in the history (None = no history).

    If deriv has a `mass_floor` (make_powered_deriv sets it), the step that
    empties the tanks is split at the moment of burnout and the mass is
    pinned to the dry mass.

    Returns dict: t, y, event (name or None), at_start (bool), history.
    """
    t0 = finite(t0, "t0")
    t_end = finite(t_end, "t_end")
    dt = finite(dt, "dt")
    if dt <= 0.0:
        raise ValueError("dt must be > 0 (the direction comes from t_end), "
                         "got %r" % dt)
    event_tol = positive(event_tol, "event_tol")
    if record_every is not None and (int(record_every) != record_every
                                     or record_every < 1):
        raise ValueError("record_every must be a positive integer or None")
    y = [finite(v, "y0[%d]" % i) for i, v in enumerate(y0)]
    events = list(events or [])
    floor = getattr(deriv, "mass_floor", None)

    t = t0
    history = [(t, list(y))] if record_every else []
    g_prev = []
    for name, g in events:
        gv = g(t, y)
        if gv <= 0.0:
            return {"t": t, "y": y, "event": name, "at_start": True,
                    "history": history}
        g_prev.append(gv)

    direction = 1.0 if t_end >= t0 else -1.0
    h_nom = dt * direction
    step_count = 0

    while (t_end - t) * direction > 1e-12:
        h = h_nom
        if (t + h - t_end) * direction > 0:
            h = t_end - t
        y_new = rk4_step(deriv, t, y, h)

        # pin the mass at the dry mass at the exact moment of burnout. Split
        # on the side *before* burnout, so every RK4 stage of that sub-step
        # still has fuel and thrust; then snap the mass to dry.
        if floor is not None and direction > 0:
            idx, dry = floor
            if y[idx] > dry and y_new[idx] < dry:
                h, y_new, _, _ = _bisect_step(
                    deriv, t, y, h, lambda tt, yy: yy[idx] > dry, 1e-10)
                y_new = list(y_new)
                y_new[idx] = dry
            elif y[idx] <= dry and y_new[idx] != y[idx]:
                y_new = list(y_new)
                y_new[idx] = y[idx]
        t_new = t + h

        if events:
            first = None
            g_new_all = []
            for k, (name, g) in enumerate(events):
                g_new = g(t_new, y_new)
                g_new_all.append(g_new)
                if g_prev[k] > 0.0 and g_new <= 0.0:
                    _, _, h_hit, y_hit = _bisect_step(
                        deriv, t, y, h,
                        lambda tt, yy, g=g: g(tt, yy) > 0.0, event_tol)
                    if first is None or abs(h_hit) < abs(first[0]):
                        first = (h_hit, y_hit, name)
            if first is not None:
                h_hit, y_hit, name = first
                if record_every:
                    history.append((t + h_hit, list(y_hit)))
                return {"t": t + h_hit, "y": y_hit, "event": name,
                        "at_start": False, "history": history}
            g_prev = g_new_all

        t, y = t_new, y_new
        step_count += 1
        if record_every and step_count % record_every == 0:
            history.append((t, list(y)))

    if record_every and (not history or history[-1][0] != t):
        history.append((t, list(y)))
    return {"t": t, "y": y, "event": None, "at_start": False,
            "history": history}


def site_state(lat_deg, lon_deg, alt_km=0.0, t_s=0.0, re=R_EARTH,
               omega=OMEGA_EARTH):
    """Inertial position and velocity of a point fixed to the rotating Earth
    (spherical Earth). Use as the initial state for an ascent run."""
    lat_deg = finite(lat_deg, "lat_deg")
    if not -90.0 <= lat_deg <= 90.0:
        raise ValueError("lat_deg must be in [-90, 90], got %r" % lat_deg)
    lat = math.radians(lat_deg)
    lon = math.radians(finite(lon_deg, "lon_deg")) + omega * finite(t_s, "t_s")
    r = re + finite(alt_km, "alt_km")
    if r <= 0:
        raise ValueError("alt_km puts the site below the centre of the Earth")
    pos = (r * math.cos(lat) * math.cos(lon),
           r * math.cos(lat) * math.sin(lon),
           r * math.sin(lat))
    vel = (-omega * pos[1], omega * pos[0], 0.0)
    return pos, vel


def local_frame(pos):
    """Unit vectors (up, east, north) at an inertial position. Undefined on
    the spin axis (the poles), where it raises ValueError."""
    x, y, z = vec3(pos, "pos", nonzero=True)
    r = math.sqrt(x * x + y * y + z * z)
    up = (x / r, y / r, z / r)
    rho = math.hypot(x, y)
    if rho <= 1e-9 * r:
        raise ValueError("east/north are undefined on the spin axis (poles)")
    east = (-y / rho, x / rho, 0.0)
    north = (-z * x / (r * rho), -z * y / (r * rho), rho / r)
    return up, east, north


def heading_vector(pos, azimuth_deg, pitch_deg):
    """Inertial unit vector for a given azimuth (from north, clockwise) and
    pitch above the local horizon. Building block for gravity-turn tests."""
    up, east, north = local_frame(pos)
    az = math.radians(finite(azimuth_deg, "azimuth_deg"))
    pt = math.radians(finite(pitch_deg, "pitch_deg"))
    ch = math.cos(pt)
    return (up[0] * math.sin(pt) + ch * (east[0] * math.sin(az) + north[0] * math.cos(az)),
            up[1] * math.sin(pt) + ch * (east[1] * math.sin(az) + north[1] * math.cos(az)),
            up[2] * math.sin(pt) + ch * (east[2] * math.sin(az) + north[2] * math.cos(az)))
