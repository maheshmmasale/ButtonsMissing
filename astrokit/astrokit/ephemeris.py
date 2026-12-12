"""Catalog ephemeris: positions and velocities of /v1/catalog nodes.

VERIFIED against the live catalog (issue #4, tests/data/catalog_live.json).
Every node in GET /v1/catalog .nodes[] carries `orbital_elements`:

    a, e, inc_deg, lon_asc_node_deg, arg_periapsis_deg, mean_anomaly_0_deg,
    period_hours, parent            (+ lat_deg, lon_deg for surface nodes)

`a` is in AU when `parent` is "sun" (heliocentric nodes) and in km in every
other frame. The pre-verification guesses (semi_major_axis_km, eccentricity,
inclination_deg, mean_anomaly_epoch_deg, orbital_period_hours = ELEMENT_KEYS)
are still accepted. Per /docs/physics:

    M(t) = M0 + 2*pi * t_hours / T_hours,   t_hours = tick * 8.64
    E - e sin E = M
    x_p = a (cos E - e),  y_p = a sqrt(1 - e^2) sin E

then rotated by (inc, RAAN, argp). The sim advances the mean anomaly with the
catalog period T, not sqrt(a^3/mu), so this module does the same. The
standard right-handed frame (z = north) is used here; the catalog's own
state_vector is Y-up, catalog = (x, z, -y) of ours (see catalog.py).

Frames: `parent` names the frame body. Nodes of the Sun frame are exact (match
the catalog state_vector to < 1 km). The catalog has NO elements for the
centres of Earth, Moon or Jupiter (the `earth` / `moon` nodes are surface
points whose parent is themselves), so a raw catalog cannot be chained to the
Sun; use catalog.prepare_catalog() to get nodes that can. A self-parent is
treated as a chain root. A period of 0 means a static node.
"""
import math

from .check import finite, positive
from .constants import SIM_HOURS_PER_TICK
from .vec import add, sub

ELEMENT_KEYS = ("semi_major_axis_km", "eccentricity", "inclination_deg",
                "lon_asc_node_deg", "arg_periapsis_deg",
                "mean_anomaly_epoch_deg", "orbital_period_hours")

# canonical key -> accepted names, tried in order. The live catalog uses the
# short names ("a", "e", ...); "a" is AU for heliocentric nodes, km elsewhere.
ELEMENT_ALIASES = {
    "semi_major_axis_km": ("semi_major_axis_km", "a"),
    "eccentricity": ("eccentricity", "e"),
    "inclination_deg": ("inclination_deg", "inc_deg"),
    "lon_asc_node_deg": ("lon_asc_node_deg",),
    "arg_periapsis_deg": ("arg_periapsis_deg",),
    "mean_anomaly_epoch_deg": ("mean_anomaly_epoch_deg",
                               "mean_anomaly_0_deg"),
    "orbital_period_hours": ("orbital_period_hours", "period_hours"),
}
AU_KM = 149597870.7

# Tried in order on the node dict, then on its orbital_elements dict.
PARENT_KEYS = ("parent", "parent_body", "parent_body_id", "parent_id",
               "parent_frame", "frame")

ID_KEYS = ("id", "node_id", "name")


# ---------------------------------------------------------------- time

def tick_to_hours(tick):
    """Sim hours since epoch at `tick` (t_hours = tick * 8.64)."""
    return finite(tick, "tick") * SIM_HOURS_PER_TICK


def hours_to_tick(t_hours):
    """Inverse of tick_to_hours; returns a float (round it yourself if you
    need a whole tick)."""
    return finite(t_hours, "t_hours") / SIM_HOURS_PER_TICK


# ---------------------------------------------------------------- Kepler

def solve_kepler_E(M, e, tol=1e-13, max_iter=100):
    """Eccentric anomaly E (rad) solving E - e sin E = M, for 0 <= e < 1.

    M is reduced to [-pi, pi] first (as the cookbook does), so the result is
    in [-pi, pi]. Newton's method kept inside the bracket [M - e, M + e]
    (which always contains the root), with bisection when a Newton step
    leaves it, so it converges for any e < 1."""
    M = finite(M, "M")
    e = finite(e, "e")
    if not 0.0 <= e < 1.0:
        raise ValueError("eccentricity must be in [0, 1) for an elliptic "
                         "orbit, got %r" % e)
    M = math.remainder(M, 2.0 * math.pi)
    if e == 0.0:
        return M
    lo, hi = M - e, M + e
    E = M if e < 0.8 else (math.pi if M >= 0 else -math.pi)
    E = min(max(E, lo), hi)
    for _ in range(max_iter):
        f = E - e * math.sin(E) - M
        if f == 0.0:
            return E
        if f < 0.0:
            lo = E
        else:
            hi = E
        fp = 1.0 - e * math.cos(E)              # >= 1 - e > 0
        nxt = E - f / fp
        if not (lo <= nxt <= hi):
            nxt = 0.5 * (lo + hi)
        if abs(nxt - E) <= tol * max(1.0, abs(E)):
            return nxt
        E = nxt
        if hi - lo <= 1e-15:
            return E
    raise RuntimeError("solve_kepler_E did not converge (M=%r, e=%r)" % (M, e))


def _elem(elem, key):
    for name in ELEMENT_ALIASES.get(key, (key,)):
        if elem.get(name) is not None:
            return finite(elem[name], "orbital_elements." + name)
    raise ValueError("orbital_elements is missing %r (tried %s)"
                     % (key, ELEMENT_ALIASES.get(key, (key,))))


def _semi_major_km(elem, heliocentric):
    """a in km. The catalog's short key "a" is AU in the Sun frame, km
    elsewhere; the explicit semi_major_axis_km key is always km."""
    a = positive(_elem(elem, "semi_major_axis_km"), "a")
    if elem.get("semi_major_axis_km") is None and heliocentric:
        a *= AU_KM
    return a


def elements_state(elem, t_hours, mu=None, heliocentric=False):
    """(r_km, v_km_s) at sim time t_hours, in the node's parent frame.

    elem : a catalog orbital_elements dict (live names or ELEMENT_KEYS).
    heliocentric : the node's parent is the Sun, so the catalog's `a` is AU.
    mu   : only used when the period is missing, to derive
           T = 2 pi sqrt(a^3/mu). Otherwise the catalog period is used for the
           mean motion n = 2 pi / T, as the sim does, even if it disagrees
           with sqrt(mu/a^3). A period of 0 means a static node (M = M0).

    Position is exactly the /docs/physics cookbook formula
    (kepler_position_km). Velocity is its analytic time derivative:
    dE/dt = n / (1 - e cos E), xdot_p = -a sin E dE/dt,
    ydot_p = a sqrt(1-e^2) cos E dE/dt, rotated with the same matrix."""
    if not isinstance(elem, dict):
        raise ValueError("orbital_elements must be a dict, got %r" % (elem,))
    t_hours = finite(t_hours, "t_hours")
    a = _semi_major_km(elem, heliocentric)
    ecc = _elem(elem, "eccentricity")
    if not 0.0 <= ecc < 1.0:
        raise ValueError("eccentricity must be in [0, 1), got %r" % ecc)
    inc = math.radians(_elem(elem, "inclination_deg"))
    raan = math.radians(_elem(elem, "lon_asc_node_deg"))
    argp = math.radians(_elem(elem, "arg_periapsis_deg"))
    m0 = math.radians(_elem(elem, "mean_anomaly_epoch_deg"))
    period = None
    for name in ELEMENT_ALIASES["orbital_period_hours"]:
        if elem.get(name) is not None:
            period = finite(elem[name], "orbital_elements." + name)
            break
    if period is None:
        if mu is None:
            raise ValueError("orbital_elements has no period; pass mu to "
                             "derive it")
        period = 2.0 * math.pi * math.sqrt(a ** 3 / positive(mu, "mu")) / 3600.0
    if period < 0:
        raise ValueError("period must be >= 0, got %r" % period)
    static = period == 0.0
    m = m0 if static else m0 + 2.0 * math.pi * (t_hours / period)
    E = solve_kepler_E(m, ecc)
    cE, sE = math.cos(E), math.sin(E)
    b = a * math.sqrt(max(0.0, 1.0 - ecc * ecc))
    x_p = a * (cE - ecc)
    y_p = b * sE
    n = 0.0 if static else 2.0 * math.pi / (period * 3600.0)   # rad/s
    Edot = n / (1.0 - ecc * cE)
    vx_p = -a * sE * Edot
    vy_p = b * cE * Edot

    cO, sO = math.cos(raan), math.sin(raan)
    cw, sw = math.cos(argp), math.sin(argp)
    ci, si = math.cos(inc), math.sin(inc)
    r11, r12 = cO * cw - sO * sw * ci, -cO * sw - sO * cw * ci
    r21, r22 = sO * cw + cO * sw * ci, -sO * sw + cO * cw * ci
    r31, r32 = sw * si, cw * si
    r = (r11 * x_p + r12 * y_p, r21 * x_p + r22 * y_p, r31 * x_p + r32 * y_p)
    v = (r11 * vx_p + r12 * vy_p, r21 * vx_p + r22 * vy_p,
         r31 * vx_p + r32 * vy_p)
    return r, v


# ---------------------------------------------------------------- catalog

def _norm_name(s):
    return "".join(ch for ch in str(s).lower() if ch.isalnum())


def _node_id(node):
    for k in ID_KEYS:
        if node.get(k) is not None:
            return node[k]
    raise ValueError("catalog node has no id (tried %s): %r" % (ID_KEYS, node))


def index_nodes(catalog_nodes):
    """Normalise catalog nodes to a dict id -> node. Accepts the .nodes[] list
    or an existing dict id -> node."""
    if isinstance(catalog_nodes, dict):
        out = dict(catalog_nodes)
    else:
        try:
            items = list(catalog_nodes)
        except TypeError:
            raise ValueError("catalog_nodes must be a list of node dicts or a "
                             "dict id -> node")
        out = {}
        for node in items:
            if not isinstance(node, dict):
                raise ValueError("catalog node must be a dict, got %r"
                                 % (node,))
            out[_node_id(node)] = node
    return out


def _resolve(index, name):
    """Map a parent/frame name to a node id, or None if no node matches."""
    if name in index:
        return name
    key = _norm_name(name)
    for nid in index:
        if _norm_name(nid) == key:
            return nid
    for nid, node in index.items():
        if isinstance(node, dict) and node.get("name") is not None \
                and _norm_name(node["name"]) == key:
            return nid
    return None


def _raw_parent(node, nid, parents):
    if parents is not None and nid in parents:
        return parents[nid]
    for src in (node, node.get("orbital_elements") or {}):
        for k in PARENT_KEYS:
            if src.get(k) is not None:
                p = src[k]
                if isinstance(p, dict):
                    p = p.get("id", p.get("name"))
                return p
    return None


def node_chain(catalog_nodes, node_id, parents=None):
    """[node_id, parent, grandparent, ..., root]. Entries that are node ids
    are returned as-is; a final parent that matches no node is returned as
    its raw name (that is the root frame, e.g. "Sun")."""
    index = index_nodes(catalog_nodes)
    nid = _resolve(index, node_id)
    if nid is None:
        raise ValueError("node %r not found in catalog" % (node_id,))
    chain = [nid]
    while True:
        p = _raw_parent(index[nid], nid, parents)
        if p is None:
            return chain
        pid = _resolve(index, p)
        if _norm_name(p) == "sun":
            # "sun" as a frame is the Sun's centre (the origin), even though
            # the live catalog also has a *node* called "sun" (a solar array
            # at 0.22 AU, itself parented to the Sun frame).
            pid = None
        if pid is None or pid == nid:
            # unknown frame, or a self-parent (the live catalog's `earth`,
            # `moon` and `sun` nodes name their own body): the frame is the
            # root of this chain and its centre is the origin.
            chain.append(p)
            return chain
        if pid in chain:
            raise ValueError("parent cycle in catalog at %r" % (pid,))
        chain.append(pid)
        nid = pid


def _t_hours(tick, t_hours):
    if (tick is None) == (t_hours is None):
        raise ValueError("pass exactly one of tick or t_hours")
    return tick_to_hours(tick) if t_hours is None else finite(t_hours,
                                                               "t_hours")


def node_state(catalog_nodes, node_id, tick=None, t_hours=None, parents=None,
               root=None, mus=None):
    """(r_km, v_km_s) of node_id at `tick` (or t_hours), relative to `root`
    (default: the top of its parent chain, e.g. the Sun).

    Sums the parent-frame states up the chain until `root` is reached; root
    may be any ancestor id/name. Nodes without orbital_elements contribute
    zero (e.g. the Sun at the origin). mus (optional {node_id: mu}) is only
    used for nodes whose elements lack orbital_period_hours."""
    index = index_nodes(catalog_nodes)
    th = _t_hours(tick, t_hours)
    chain = node_chain(index, node_id, parents)
    stop = None
    if root is not None:
        rid = _resolve(index, root)
        for k, c in enumerate(chain):
            if c == rid or c == root or _norm_name(c) == _norm_name(root):
                stop = k
                break
        if stop is None:
            raise ValueError("%r is not an ancestor of %r (chain: %s)"
                             % (root, node_id, chain))
    else:
        stop = len(chain) - 1
    r, v = (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)
    for c in chain[:stop]:
        node = index[c]
        elem = node.get("orbital_elements")
        if not elem:
            continue
        mu = None
        if mus is not None:
            p = chain[chain.index(c) + 1]
            mu = mus.get(p, mus.get(c))
        parent = chain[chain.index(c) + 1]
        dr, dv = elements_state(elem, th, mu=mu,
                                heliocentric=_norm_name(parent) == "sun")
        r, v = add(r, dr), add(v, dv)
    return r, v


def common_ancestor(catalog_nodes, a_id, b_id, parents=None):
    """Nearest frame that is an ancestor of (or equal to) both nodes."""
    ca = node_chain(catalog_nodes, a_id, parents)
    cb = node_chain(catalog_nodes, b_id, parents)
    nb = [_norm_name(x) for x in cb]
    for x in ca:
        if _norm_name(x) in nb:
            return x
    raise ValueError("%r and %r share no common frame (chains %s / %s); add "
                     "the missing frame bodies to the catalog or pass "
                     "parents=" % (a_id, b_id, ca, cb))


def relative_state(catalog_nodes, a_id, b_id, tick=None, t_hours=None,
                   parents=None, mus=None):
    """State of b relative to a, (r_b - r_a, v_b - v_a), computed in their
    nearest common frame (so Earth-orbit pairs never go through the Sun and
    lose precision)."""
    index = index_nodes(catalog_nodes)
    root = common_ancestor(index, a_id, b_id, parents)
    ra, va = node_state(index, a_id, tick, t_hours, parents, root, mus)
    rb, vb = node_state(index, b_id, tick, t_hours, parents, root, mus)
    return sub(rb, ra), sub(vb, va)
