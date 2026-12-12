"""Make the live /v1/catalog usable by astrokit.ephemeris / transfer.

Verified against the live catalog (issue #4). What the raw catalog gives and
does not give:

  * Sun-frame nodes (planets, asteroids, `sun`): elements are exact.
    `orbital_elements.a` is AU there and km everywhere else.
  * Mars frame: `mars` is the planet centre, so mars_phobos, mars_deimos and
    low_mars_orbit chain exactly.
  * Earth, Moon and Jupiter: NO centre node. `earth` and `moon` are surface
    points whose parent is themselves (a = body radius, period = rotation
    period or 0); Jupiter has no node at all. So Earth-orbit nodes cannot be
    chained to the Sun from elements alone.
  * Every node (and space_catalog asset) has a `state_vector`
    {pos_km, vel_kms, ...} at the catalog `tick`. pos_km is HELIOCENTRIC in a
    Y-up frame: catalog (x, y, z) = our (x, z, -y), where ours is the usual
    ecliptic frame with z north. vel_kms is relative to the node's PARENT
    frame (the `moon` node's 1.04 km/s is its geocentric speed; a Mars-frame
    node's is relative to Mars), so it cannot anchor a heliocentric velocity.

prepare_catalog() recovers each missing frame centre POSITION from the
state_vector of a child orbit node (centre = child pos - child Kepler pos in
its frame). Centre velocities: Moon = the `moon` node's geocentric vel_kms;
Earth and Jupiter = ASSUMED J2000 shape (a, e from the JPL mean elements,
prograde in the ecliptic, true anomaly > 0 as on 2000-01-13), phased by the
catalog position (the catalog's Earth is at heliocentric longitude 112.9
deg, r = 0.9836 AU at tick 34, i.e. the real J2000 ephemeris). The result is
exact at the catalog tick and two-body afterwards. Returns nodes that
node_state / relative_state / porkchop accept:

  * `earth` and `moon` become the body CENTRES (their surface-spin elements
    are kept under `surface_elements`), `jupiter` is added;
  * Earth-Moon and Sun-Earth Lagrange frames (earth_moon_l1/l2/l4/l5,
    sun_earth_l1/l2), which have no centre either, are approximated as
    Earth-centred (`approximate_frame: True`; a few percent position error).

The fitted centres are exact at the catalog tick and two-body afterwards
(good for planning, not a replacement for the live sim). Positions of nodes
around Earth/Moon/Jupiter are then relative-exact in their own frame.
"""
import copy
import math

from .check import finite
from .constants import AU_KM, MU_EARTH, MU_SUN, SIM_HOURS_PER_TICK
from .ephemeris import elements_state, index_nodes, node_state
from .kepler import elements as state_to_elements
from .vec import add, sub

# frame body -> (parent frame, mu of the parent for the two-body fit)
FRAME_CENTRES = {"earth": ("sun", MU_SUN), "moon": ("earth", MU_EARTH),
                 "jupiter": ("sun", MU_SUN)}
# ASSUMED heliocentric orbit shapes (JPL J2000 mean elements): a [AU], e
HELIO_SHAPE = {"earth": (1.00000261, 0.01671123),
               "jupiter": (5.20288700, 0.04838624)}
# frames without a centre of their own, approximated as Earth-centred
APPROX_EARTH_FRAMES = ("earth_moon_l1", "earth_moon_l2", "earth_moon_l4",
                       "earth_moon_l5", "sun_earth_l1", "sun_earth_l2")


def from_catalog_frame(v):
    """Catalog (Y-up) vector -> astrokit (ecliptic, z north)."""
    return (v[0], -v[2], v[1])


def to_catalog_frame(v):
    """astrokit vector -> catalog (Y-up) frame."""
    return (v[0], v[2], -v[1])


def _parent(node):
    return (node.get("orbital_elements") or {}).get("parent")


def _mean_anomaly_deg(e, nu_deg):
    nu = math.radians(nu_deg)
    E = 2.0 * math.atan2(math.sqrt(1.0 - e) * math.sin(nu / 2.0),
                         math.sqrt(1.0 + e) * math.cos(nu / 2.0))
    return math.degrees(E - e * math.sin(E)) % 360.0


# The sim advances mean anomaly with the CATALOG period, not sqrt(a^3/mu). The
# frame centres have no period of their own, so borrow it from a node that
# shares the body's motion: the Earth-Moon L1 node moves with the Moon
# (655.728 h = sidereal month), the Sun-Earth L1 node with Earth (8766 h).
PERIOD_DONORS = {"moon": "lunar_gateway", "earth": "sel1_sentinel"}


def _fit_elements(r, v, mu, parent, t0_hours, period_h=None):
    """Two-body fit of a centre's state at t0 -> catalog-style elements in km
    (canonical keys), M0 referred back to t = 0. period_h overrides the
    two-body period (mean anomaly at t0 is unchanged)."""
    el = state_to_elements(r, v, mu)
    period_h = period_h or el["period_s"] / 3600.0
    m_now = _mean_anomaly_deg(el["e"], el["nu"])
    m0 = (m_now - 360.0 * t0_hours / period_h) % 360.0
    return {"semi_major_axis_km": el["a"], "eccentricity": el["e"],
            "inclination_deg": el["i"], "lon_asc_node_deg": el["raan"],
            "arg_periapsis_deg": el["argp"], "mean_anomaly_epoch_deg": m0,
            "orbital_period_hours": period_h, "parent": parent}


def _centre_position(index, frame, t0_hours):
    """Heliocentric ecliptic position of a frame body's CENTRE at t0, from the
    state_vector of child orbit nodes; also the max disagreement (km)
    between children."""
    estimates = []
    for nid, node in index.items():
        if nid == frame or _parent(node) != frame or \
                node.get("kind") == "surface":
            continue                       # surface points spin with lat/lon
        oe, sv = node.get("orbital_elements"), node.get("state_vector")
        if not oe or not sv or not oe.get("period_hours"):
            continue
        rel_r, _ = elements_state(oe, t0_hours, heliocentric=False)
        estimates.append(sub(from_catalog_frame(sv["pos_km"]), rel_r))
    if not estimates:
        raise ValueError("no child orbit node with a state_vector to anchor "
                         "frame %r" % frame)
    r0 = estimates[0]
    return r0, max(math.dist(r0, r) for r in estimates)


def _helio_velocity(frame, r0):
    """Velocity for a heliocentric centre at position r0 on the ASSUMED
    HELIO_SHAPE orbit: prograde in the ecliptic, true anomaly in (0, pi)."""
    a_au, e = HELIO_SHAPE[frame]
    a = a_au * AU_KM
    p = a * (1.0 - e * e)
    R = math.sqrt(r0[0] ** 2 + r0[1] ** 2 + r0[2] ** 2)
    cos_nu = (p / R - 1.0) / e
    if not -1.0 <= cos_nu <= 1.0:
        raise ValueError("%s centre r=%.0f km is outside its assumed orbit "
                         "shape" % (frame, R))
    sin_nu = math.sqrt(1.0 - cos_nu * cos_nu)
    rhat = tuple(x / R for x in r0)
    that = (-rhat[1], rhat[0], 0.0)            # z-hat x r-hat: prograde
    k = math.sqrt(MU_SUN / p)
    return tuple(k * (e * sin_nu * rh + (1.0 + e * cos_nu) * th)
                 for rh, th in zip(rhat, that))


def prepare_catalog(catalog):
    """catalog: the GET /v1/catalog dict (needs .nodes and .tick). Returns
    {"tick", "nodes", "anchors"}: `nodes` is a deep-copied list usable with
    astrokit.ephemeris / transfer; `anchors` reports, per fitted frame centre,
    the heliocentric state at the catalog tick and the child disagreement."""
    tick0 = finite(catalog["tick"], "catalog.tick")
    t0h = tick0 * SIM_HOURS_PER_TICK
    nodes = copy.deepcopy(list(catalog["nodes"]))
    index = index_nodes(nodes)

    centres = {}                  # frame -> (r, v) heliocentric/ecliptic
    anchors = {}
    for frame in ("earth", "jupiter", "moon"):    # parent before child
        r, err = _centre_position(index, frame, t0h)
        parent, mu = FRAME_CENTRES[frame]
        if frame == "moon":
            if "moon" not in index or not index["moon"].get("state_vector"):
                raise ValueError("moon node with state_vector required")
            pr, pv = centres[parent]
            r_rel = sub(r, pr)
            v_rel = from_catalog_frame(index["moon"]["state_vector"]["vel_kms"])
            v = add(pv, v_rel)
        else:
            v = _helio_velocity(frame, r)
            r_rel, v_rel = r, v
        centres[frame] = (r, v)
        donor = index.get(PERIOD_DONORS.get(frame, ""))
        period = ((donor or {}).get("orbital_elements") or {}).get(
            "period_hours")
        fit = _fit_elements(r_rel, v_rel, mu, parent, t0h, period or None)
        anchors[frame] = {"pos_km": r, "vel_kms": v,
                          "child_disagreement_km": err, "elements": fit}
        if frame in index:                       # earth, moon: surface nodes
            node = index[frame]
            node["surface_elements"] = node.get("orbital_elements")
            node["orbital_elements"] = dict(fit)
            node["is_frame_centre"] = True
        else:                                    # jupiter: no node at all
            nodes.append({"id": frame, "name": frame.title() + " (centre)",
                          "kind": "frame", "body_id": frame,
                          "orbital_elements": dict(fit),
                          "is_frame_centre": True})
            index[frame] = nodes[-1]

    for node in nodes:
        oe = node.get("orbital_elements")
        if oe and oe.get("parent") in APPROX_EARTH_FRAMES:
            oe["parent_raw"] = oe["parent"]
            oe["parent"] = "earth"
            node["approximate_frame"] = True
    return {"tick": tick0, "nodes": nodes, "anchors": anchors}


def catalog_position(prepared, node_id, tick=None):
    """Heliocentric (r_km, v_km_s) of a node at `tick` (default: the catalog
    tick) from a prepare_catalog() result, in astrokit's ecliptic frame."""
    t = prepared["tick"] if tick is None else tick
    return node_state(prepared["nodes"], node_id, tick=t)
