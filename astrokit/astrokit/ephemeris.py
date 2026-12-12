"""Catalog ephemeris: positions and velocities of /v1/catalog nodes.

The sim publishes, for every node in GET /v1/catalog .nodes[], an
`orbital_elements` dict with

    semi_major_axis_km, eccentricity, inclination_deg, lon_asc_node_deg,
    arg_periapsis_deg, mean_anomaly_epoch_deg, orbital_period_hours

in the node's parent frame (hierarchical ParentBody frames: Sun, Earth, Moon,
EarthMoonL1/L2/L4/L5, SunEarthL1/L2, Mars, Jupiter). Per /docs/physics:

    M(t) = M0 + 2*pi * t_hours / T_hours,   t_hours = tick * 8.64
    E - e sin E = M
    x_p = a (cos E - e),  y_p = a sqrt(1 - e^2) sin E

then rotated by (inc, RAAN, argp). Note the sim advances the mean anomaly with
the catalog period T, not sqrt(a^3/mu), so this module does the same.

Parent lookup (ASSUMPTION): the catalog's parent-field name has not been
verified (the endpoint needs auth). A node's parent is taken from the first of
PARENT_KEYS present on the node (or inside its orbital_elements), unless you
pass an explicit `parents` mapping {node_id: parent_id_or_None}. Parent values
are matched to node ids exactly, then case-insensitively ignoring punctuation
("EarthMoonL1" matches "earth_moon_l1"). A parent that matches no node ends
the chain and becomes that chain's root frame (e.g. "Sun" at the origin). If
a frame body such as "Earth" is not itself in .nodes[], append a synthetic
node for it (with its heliocentric elements) so its children can be related
to the rest of the system.
"""
import math

from .check import finite, positive
from .constants import SIM_HOURS_PER_TICK
from .vec import add, sub

ELEMENT_KEYS = ("semi_major_axis_km", "eccentricity", "inclination_deg",
                "lon_asc_node_deg", "arg_periapsis_deg",
                "mean_anomaly_epoch_deg", "orbital_period_hours")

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
    if key not in elem or elem[key] is None:
        raise ValueError("orbital_elements is missing %r" % key)
    return finite(elem[key], "orbital_elements." + key)


def elements_state(elem, t_hours, mu=None):
    """(r_km, v_km_s) at sim time t_hours, in the node's parent frame.

    elem : a catalog orbital_elements dict (see ELEMENT_KEYS).
    mu   : only used when orbital_period_hours is missing/None, to derive
           T = 2 pi sqrt(a^3/mu). Otherwise the catalog period is used for the
           mean motion n = 2 pi / T, as the sim does, even if it disagrees
           with sqrt(mu/a^3).

    Position is exactly the /docs/physics cookbook formula
    (kepler_position_km). Velocity is its analytic time derivative:
    dE/dt = n / (1 - e cos E), xdot_p = -a sin E dE/dt,
    ydot_p = a sqrt(1-e^2) cos E dE/dt, rotated with the same matrix."""
    if not isinstance(elem, dict):
        raise ValueError("orbital_elements must be a dict, got %r" % (elem,))
    t_hours = finite(t_hours, "t_hours")
    a = positive(_elem(elem, "semi_major_axis_km"), "semi_major_axis_km")
    ecc = _elem(elem, "eccentricity")
    if not 0.0 <= ecc < 1.0:
        raise ValueError("eccentricity must be in [0, 1), got %r" % ecc)
    inc = math.radians(_elem(elem, "inclination_deg"))
    raan = math.radians(_elem(elem, "lon_asc_node_deg"))
    argp = math.radians(_elem(elem, "arg_periapsis_deg"))
    m0 = math.radians(_elem(elem, "mean_anomaly_epoch_deg"))
    if elem.get("orbital_period_hours") is not None:
        period_h = positive(elem["orbital_period_hours"],
                            "orbital_elements.orbital_period_hours")
    elif mu is not None:
        mu = positive(mu, "mu")
        period_h = 2.0 * math.pi * math.sqrt(a ** 3 / mu) / 3600.0
    else:
        raise ValueError("orbital_elements has no orbital_period_hours; pass "
                         "mu to derive it")

    m = m0 + 2.0 * math.pi * (t_hours / period_h)
    E = solve_kepler_E(m, ecc)
    cE, sE = math.cos(E), math.sin(E)
    b = a * math.sqrt(max(0.0, 1.0 - ecc * ecc))
    x_p = a * (cE - ecc)
    y_p = b * sE
    n = 2.0 * math.pi / (period_h * 3600.0)        # rad/s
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
        if pid is None:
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
        dr, dv = elements_state(elem, th, mu=mu)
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
