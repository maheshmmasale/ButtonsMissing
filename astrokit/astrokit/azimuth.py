"""Launch azimuth for a target inclination, using the Space Race server's
launch geometry.

Azimuth is measured clockwise from north (0 = north, 90 = east).

What the server does with `launch_azimuth_deg` (/docs/physics section 2):
    cos(inc_achieved) = cos(lat) * sin(az)          # direct-ascent inclination
    v_rot = 465.1 * cos(lat) * sin(az)   (m/s)      # rotational assist
    dv_plane = 2 * v_orb * sin(|inc_achieved - inc_target| / 2)
and `az` must lie inside the spaceport's [min_azimuth_deg, max_azimuth_deg].

The first formula is the classic *inertial* azimuth relation, so the value to
send is `launch_azimuth_deg()` (= `inertial_azimuth_deg()`): 44.96 deg from
Cape Canaveral (28.57 N) into leo_return (51.64 deg), which the official
astrodynamics cookbook confirms (its 0.25 deg scan returns 45.0).
`rotating_azimuth_deg()` is the physically flown ground-relative heading of a
real rocket; sending it to this server lands you ~1.8 deg off in inclination
and costs ~0.24 km/s of plane change.

Each inclination can be reached on two passes: the ascending node (heading
north-ish) or the descending node (heading south-ish). The corridor decides
which one a given pad can fly.
"""
import math

from .check import finite, positive
from .constants import MU_EARTH, R_EARTH, OMEGA_EARTH, V_ROT_EQ_MS


def _check(lat_deg, inc_deg):
    lat_deg = finite(lat_deg, "lat_deg")
    inc_deg = finite(inc_deg, "inc_deg")
    if not -90.0 <= lat_deg <= 90.0:
        raise ValueError("lat_deg must be in [-90, 90], got %r" % lat_deg)
    if abs(lat_deg) > 89.999:
        raise ValueError("launch azimuth is undefined at the poles "
                         "(lat %r): every direction is south/north" % lat_deg)
    if not 0.0 <= inc_deg <= 180.0:
        hint = ""
        if inc_deg < 0:
            hint = (" Inclination is never negative: retrograde orbits are "
                    "90-180 deg (e.g. sun-synchronous ~97.8), and whether you "
                    "head north or south is set by `node`.")
        raise ValueError("inc_deg must be in [0, 180], got %r.%s"
                         % (inc_deg, hint))
    cl = math.cos(math.radians(lat_deg))
    ci = math.cos(math.radians(inc_deg))
    if abs(ci) > cl + 1e-12:
        raise ValueError(
            "inclination %.3f deg is not reachable from latitude %.3f deg "
            "without a plane change: the lowest direct inclination is %.3f deg "
            "(and the highest is %.3f deg); use corridor_azimuth() to price "
            "the plane change"
            % (inc_deg, lat_deg, abs(lat_deg), 180.0 - abs(lat_deg)))
    return cl, ci


def inclination_from_azimuth(lat_deg, az_deg):
    """Inclination the server gives a direct ascent: cos(i) = cos(lat) sin(az)."""
    lat_deg = finite(lat_deg, "lat_deg")
    az_deg = finite(az_deg, "az_deg")
    c = math.cos(math.radians(lat_deg)) * math.sin(math.radians(az_deg))
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def v_rot_ms(lat_deg, az_deg):
    """Server's rotational assist along the launch azimuth, m/s."""
    return (V_ROT_EQ_MS * math.cos(math.radians(finite(lat_deg, "lat_deg")))
            * math.sin(math.radians(finite(az_deg, "az_deg"))))


def plane_change_dv_ms(v_orb_ms, inc_achieved_deg, inc_target_deg):
    """Server's upper-stage plane-change penalty, m/s."""
    di = math.radians(abs(inc_achieved_deg - inc_target_deg))
    return 2.0 * v_orb_ms * math.sin(di / 2.0)


def inertial_azimuth_deg(lat_deg, inc_deg, node="ascending"):
    """Azimuth of the inertial orbital velocity at the launch site, i.e. the
    solution of cos(inc) = cos(lat) * sin(az)."""
    cl, ci = _check(lat_deg, inc_deg)
    s = max(-1.0, min(1.0, ci / cl))
    beta = math.degrees(math.asin(s))
    if node == "descending":
        beta = 180.0 - beta
    elif node != "ascending":
        raise ValueError("node must be 'ascending' or 'descending'")
    return beta % 360.0


def launch_azimuth_deg(lat_deg, inc_deg, node="ascending"):
    """The value to send as `launch_azimuth_deg` to reach `inc_deg` with no
    plane change. Check it against the pad corridor, or use
    corridor_azimuth(), which does."""
    return inertial_azimuth_deg(lat_deg, inc_deg, node)


def rotating_azimuth_deg(lat_deg, inc_deg, alt_km=200.0, node="ascending",
                         mu=MU_EARTH, re=R_EARTH, omega=OMEGA_EARTH):
    """Ground-relative (rotating-frame) heading a real rocket would fly to
    reach `inc_deg` at a circular orbit of altitude `alt_km`. NOT what the
    Space Race server expects (see module docstring); kept for reference and
    for 3D simulations.

    Returns (azimuth_deg, ground_relative_speed_km_s).
    """
    beta_i = math.radians(inertial_azimuth_deg(lat_deg, inc_deg, node))
    alt_km = finite(alt_km, "alt_km")
    if alt_km < 0:
        raise ValueError("alt_km must be >= 0, got %r" % alt_km)
    mu = positive(mu, "mu")
    re = positive(re, "re")
    omega = finite(omega, "omega")
    v_orb = math.sqrt(mu / (re + alt_km))
    v_eq = omega * re * math.cos(math.radians(lat_deg))
    v_east = v_orb * math.sin(beta_i) - v_eq
    v_north = v_orb * math.cos(beta_i)
    az = math.degrees(math.atan2(v_east, v_north)) % 360.0
    return az, math.hypot(v_east, v_north)


def _v_orb_ms(alt_km, mu, re):
    alt_km = finite(alt_km, "alt_km")
    if alt_km < 0:
        raise ValueError("alt_km must be >= 0, got %r" % alt_km)
    return 1000.0 * math.sqrt(positive(mu, "mu") / (positive(re, "re") + alt_km))


def corridor_azimuth(lat_deg, min_az_deg, max_az_deg, inc_deg, alt_km=400.0,
                     v_orb_ms=None, step_deg=None, mu=MU_EARTH, re=R_EARTH):
    """Best azimuth inside a pad's [min_az_deg, max_az_deg] corridor for a
    target inclination, by the server's cost: dv_plane - v_rot.

    v_orb_ms defaults to circular speed at alt_km (the cookbook uses
    7668 m/s). By default the exact no-plane-change azimuths (both nodes)
    are tried alongside a fine 0.01 deg scan, so the answer is exact when the
    corridor allows it. Pass step_deg=0.25 to reproduce the cookbook's scan.

    Returns a dict: az_deg, inc_achieved_deg, v_rot_ms, dv_plane_ms, cost_ms
    (negative = net gain), node ("ascending"/"descending"/None).
    """
    lat_deg = finite(lat_deg, "lat_deg")
    lo = finite(min_az_deg, "min_az_deg")
    hi = finite(max_az_deg, "max_az_deg")
    inc_deg = finite(inc_deg, "inc_deg")
    if not 0.0 <= inc_deg <= 180.0:
        raise ValueError("inc_deg must be in [0, 180], got %r" % inc_deg)
    if abs(lat_deg) > 89.999:
        raise ValueError("lat_deg must be inside (-90, 90), got %r" % lat_deg)
    if hi < lo:
        hi += 360.0                      # corridor wraps through north
    if hi - lo > 360.0:
        raise ValueError("corridor wider than 360 deg: [%r, %r]"
                         % (min_az_deg, max_az_deg))
    v_orb = (positive(v_orb_ms, "v_orb_ms") if v_orb_ms is not None
             else _v_orb_ms(alt_km, mu, re))

    def in_corridor(az):
        a = (az - lo) % 360.0
        return a <= (hi - lo) + 1e-9

    cands = []
    if step_deg is None:
        n = max(1, int(math.ceil((hi - lo) / 0.01)))
        cl = math.cos(math.radians(lat_deg))
        ci = math.cos(math.radians(inc_deg))
        if abs(ci) <= cl + 1e-12:
            for node in ("ascending", "descending"):
                az = inertial_azimuth_deg(lat_deg, inc_deg, node)
                if in_corridor(az):
                    cands.append((lo + (az - lo) % 360.0, node))
    else:
        step_deg = positive(step_deg, "step_deg")
        n = max(1, int(round((hi - lo) / step_deg)))
    for k in range(n + 1):
        cands.append((lo + (hi - lo) * k / n, None))

    best = None
    for az, node in cands:
        inc_a = inclination_from_azimuth(lat_deg, az)
        dvp = plane_change_dv_ms(v_orb, inc_a, inc_deg)
        vr = v_rot_ms(lat_deg, az)
        cost = dvp - vr
        if best is None or cost < best["cost_ms"] - 1e-12:
            best = {"az_deg": az % 360.0,
                    # same heading written inside the literal [min, max]
                    # (e.g. -10 for a [-25, 95] corridor instead of 350)
                    "az_in_corridor_deg": az,
                    "inc_achieved_deg": inc_a,
                    "v_rot_ms": vr, "dv_plane_ms": dvp, "cost_ms": cost,
                    "node": node}
    if best["node"] is None:
        # label the node by heading: north-going (cos az > 0) is ascending
        best["node"] = ("ascending" if math.cos(math.radians(best["az_deg"]))
                        >= 0 else "descending")
    return best


def azimuth_options(lat_deg, inc_deg, alt_km=200.0, **kw):
    """Both nodes for quick comparison in logs: the value to send
    (`send_deg`), the rotating-frame heading, and the server's v_rot."""
    out = {}
    for node in ("ascending", "descending"):
        send = launch_azimuth_deg(lat_deg, inc_deg, node)
        az_r, v = rotating_azimuth_deg(lat_deg, inc_deg, alt_km, node, **kw)
        out[node] = {
            "send_deg": send,
            "rotating_deg": az_r,
            "v_rot_ms": v_rot_ms(lat_deg, send),
            "ground_speed_km_s": v,
        }
    return out


def _site_fields(site):
    """(name, lat, min_az, max_az) from a catalog spaceport dict or a
    (name, lat[, min_az, max_az]) tuple. Missing corridor = no limit."""
    if isinstance(site, dict):
        name = site.get("id", site.get("name"))
        lat = site.get("lat_deg")
        lo = site.get("min_azimuth_deg", 0.0)
        hi = site.get("max_azimuth_deg", 360.0)
    else:
        name, lat = site[0], site[1]
        lo, hi = (site[2], site[3]) if len(site) >= 4 else (0.0, 360.0)
    lat = finite(lat, "lat_deg of site %r" % (name,))
    return name, lat, finite(lo, "min_azimuth_deg of %r" % (name,)), \
        finite(hi, "max_azimuth_deg of %r" % (name,))


def best_site(sites, inc_deg, alt_km=400.0, mu=MU_EARTH, re=R_EARTH):
    """Rank launch sites for a target inclination by the server's cost
    (dv_plane - v_rot, m/s; lower is better).

    `sites` is a list of catalog spaceport records (dicts with id, lat_deg,
    min_azimuth_deg, max_azimuth_deg, as in GET /v1/catalog
    .earth_spaceports[]) or (name, lat_deg[, min_az, max_az]) tuples.
    Returns dicts sorted best first: site, lat_deg, plus corridor_azimuth()'s
    fields. Excludes gravity/drag losses and cost multipliers; weigh
    manufacturing_cost_mult / propellant_cost_mult / base_clear_weather_prob
    from the record yourself.
    """
    inc_deg = finite(inc_deg, "inc_deg")
    if inc_deg < 0 or inc_deg > 180:
        raise ValueError("inc_deg must be in [0, 180], got %r" % inc_deg)
    if not sites:
        raise ValueError("sites is empty")
    v_orb = _v_orb_ms(alt_km, mu, re)
    rows = []
    for site in sites:
        name, lat, lo, hi = _site_fields(site)
        row = corridor_azimuth(lat, lo, hi, inc_deg, v_orb_ms=v_orb)
        row["site"] = name
        row["lat_deg"] = lat
        rows.append(row)
    rows.sort(key=lambda r: r["cost_ms"])
    return rows
