"""Patched-conic transfer planner: choose `tof_hours` (and a departure tick)
for launch_transit the way the server prices it.

/docs/physics: "The server evaluates the 3D patched-conic Lambert transfer at
(depart_sim_hours, tof_hours) and computes ejection + capture burns", with
the Oberth burn from a circular parking orbit r_p:
    v_circ = sqrt(mu / r_p), v_esc = sqrt(2) v_circ
    dv_oberth = sqrt(v_inf^2 + v_esc^2) - v_circ
Parking altitudes are per body (constants.BODIES: Earth 220 km, Moon 100 km,
Mars 250 km, ...). tof_hours must be in 1.0..200000.0.

Two kinds of transfer:
  * between bodies (Earth -> Mars, Earth -> Moon): Lambert in the bodies'
    common parent frame (Sun, or Earth for the Moon), v_inf at each end,
    Oberth ejection/capture from/into the parking orbits;
  * between two orbits around the same body (leo_return -> geo_ring): plain
    Lambert between the two nodes' states, dv at both ends, no Oberth.

The Lambert solver is zero-revolution only and rejects transfer angles
within 0.01 deg of 0/180 (a textbook Hohmann); those grid cells are skipped,
so use a grid fine enough to land a degree or two off 180.
"""
import math

from .check import finite, positive
from .constants import BODIES, MU_SUN, MU_EARTH, MU_MOON, MU_MARS, \
    MU_JUPITER, SIM_HOURS_PER_TICK
from .lambert import lambert
from .ephemeris import index_nodes, node_chain, node_state, _norm_name, \
    _resolve
from .vec import sub, norm, cross

TOF_MIN_H = 1.0
TOF_MAX_H = 200000.0

# mu of the frame bodies that can be a transfer's central body, km^3/s^2
FRAME_MU = {"sun": MU_SUN, "earth": MU_EARTH, "moon": MU_MOON,
            "mars": MU_MARS, "jupiter": MU_JUPITER}


def check_tof_hours(tof_hours):
    """Validate a tof_hours value against the server's range."""
    th = finite(tof_hours, "tof_hours")
    if not TOF_MIN_H <= th <= TOF_MAX_H:
        raise ValueError("tof_hours must be in %g..%g, got %r"
                         % (TOF_MIN_H, TOF_MAX_H, th))
    return th


def _body_key(name):
    """'Earth' / 'earth' / 'EARTH' -> 'earth' if it is in BODIES/FRAME_MU."""
    k = _norm_name(name)
    for b in list(BODIES) + list(FRAME_MU):
        if _norm_name(b) == k:
            return b
    return None


def oberth_dv(v_inf_km_s, body=None, mu=None, r_park_km=None):
    """Burn (km/s) between a circular parking orbit and a hyperbola with
    excess speed v_inf: sqrt(v_inf^2 + v_esc^2) - v_circ. Give `body`
    (BODIES key, uses its parking orbit) or explicit mu and r_park_km."""
    v_inf = finite(v_inf_km_s, "v_inf_km_s")
    if v_inf < 0:
        raise ValueError("v_inf must be >= 0")
    if body is not None:
        key = _body_key(body)
        if key is None or key not in BODIES:
            raise ValueError("unknown body %r (one of %s)"
                             % (body, ", ".join(sorted(BODIES))))
        b = BODIES[key]
        mu = b["mu"] if mu is None else mu
        r_park_km = (b["radius_km"] + b["parking_alt_km"]
                     if r_park_km is None else r_park_km)
    mu = positive(mu, "mu")
    r_park_km = positive(r_park_km, "r_park_km")
    v_circ = math.sqrt(mu / r_park_km)
    v_esc = math.sqrt(2.0) * v_circ
    return math.sqrt(v_inf * v_inf + v_esc * v_esc) - v_circ


def transfer_cost(r1, v1_body, r2, v2_body, tof_s, mu_central,
                  depart_body=None, arrive_body=None, capture=True,
                  prograde=True):
    """Price one transfer. r1/v1_body: departure body (or orbit) state in the
    central frame; r2/v2_body: arrival state at tof_s later.

    With depart_body / arrive_body (BODIES keys) the ends are patched conics:
    dv = oberth_dv(v_inf) from/into that body's parking orbit. Without them
    the ends are plain velocity changes (orbit-to-orbit around one body).
    capture=False drops the arrival burn (flyby / impact / aerocapture).

    Returns a dict, or raises ValueError when Lambert has no solution."""
    h_ref = cross(r1, v1_body)
    if norm(h_ref) == 0.0:
        h_ref = None
    v1, v2 = lambert(r1, r2, tof_s, mu=mu_central, prograde=prograde,
                     h_ref=h_ref)
    vinf_out = norm(sub(v1, v1_body))
    vinf_in = norm(sub(v2, v2_body))
    if depart_body is not None:
        dv1 = oberth_dv(vinf_out, depart_body)
    else:
        dv1 = vinf_out
    if not capture:
        dv2 = 0.0
    elif arrive_body is not None:
        dv2 = oberth_dv(vinf_in, arrive_body)
    else:
        dv2 = vinf_in
    return {"v_inf_out": vinf_out, "v_inf_in": vinf_in, "dv_eject": dv1,
            "dv_capture": dv2, "dv_total": dv1 + dv2, "v1": v1, "v2": v2}


def porkchop(catalog_nodes, from_id, to_id, depart_ticks, tof_hours_list,
             central_mu=None, capture=True, prograde=True, parents=None,
             patched=None):
    """Grid search over (depart_tick, tof_hours) for the cheapest transfer.

    from_id / to_id are catalog node ids (e.g. "earth" and "mars", or
    "leo_return" and "geo_ring"). The central body is their nearest common
    parent frame; its mu comes from central_mu or FRAME_MU. patched=None
    decides automatically: patched conics (Oberth at both ends) when both
    end is a body in constants.BODIES that orbits the central body (eject
    from / capture into its parking orbit), otherwise that end is a plain
    velocity match with the orbit node (leo_return -> moon: plain departure
    burn from LEO, Oberth capture into low lunar orbit).

    Returns (best, table): best is the cheapest row, a dict with depart_tick,
    tof_hours, dv_eject, dv_capture, dv_total (km/s), v_inf_out/in; table
    holds every solved cell. Raises ValueError if no cell solves."""
    index = index_nodes(catalog_nodes)
    ca = node_chain(index, from_id, parents)
    cb = node_chain(index, to_id, parents)
    nb = [_norm_name(x) for x in cb]
    central = None
    for x in ca:
        if _norm_name(x) in nb:
            central = x
            break
    if central is None:
        raise ValueError("%r and %r share no parent frame" % (from_id, to_id))
    if central_mu is None:
        key = _body_key(central)
        if key is None or key not in FRAME_MU:
            raise ValueError("unknown mu for central frame %r: pass "
                             "central_mu=" % (central,))
        central_mu = FRAME_MU[key]
    central_mu = positive(central_mu, "central_mu")

    fa = _body_key(_resolve(index, from_id) or from_id)
    fb = _body_key(_resolve(index, to_id) or to_id)
    if patched is None:
        # per end: a body in BODIES means park/escape via an Oberth burn
        dep_body = fa if fa in BODIES else None
        arr_body = fb if fb in BODIES else None
    elif patched:
        if fa not in BODIES or fb not in BODIES:
            raise ValueError("patched=True needs both ends to be BODIES keys")
        dep_body, arr_body = fa, fb
    else:
        dep_body = arr_body = None

    for end in (from_id, to_id):
        if _norm_name(_resolve(index, end) or end) == _norm_name(central):
            raise ValueError(
                "%r is the central body of this transfer; plan from/to an "
                "orbit node around it instead (e.g. leo_return -> moon)"
                % (end,))
    tofs = [check_tof_hours(t) for t in tof_hours_list]
    table, best = [], None
    for tick in depart_ticks:
        t0 = finite(tick, "depart_tick") * SIM_HOURS_PER_TICK
        r1, v1 = node_state(index, from_id, t_hours=t0, parents=parents,
                            root=central)
        for th in tofs:
            r2, v2 = node_state(index, to_id, t_hours=t0 + th,
                                parents=parents, root=central)
            try:
                c = transfer_cost(r1, v1, r2, v2, th * 3600.0, central_mu,
                                  dep_body, arr_body, capture, prograde)
            except (ValueError, RuntimeError):
                continue
            row = {"depart_tick": tick, "tof_hours": th,
                   "dv_eject": c["dv_eject"], "dv_capture": c["dv_capture"],
                   "dv_total": c["dv_total"], "v_inf_out": c["v_inf_out"],
                   "v_inf_in": c["v_inf_in"]}
            table.append(row)
            if best is None or row["dv_total"] < best["dv_total"]:
                best = row
    if best is None:
        raise ValueError("no (depart_tick, tof_hours) cell produced a "
                         "Lambert solution")
    return best, table
