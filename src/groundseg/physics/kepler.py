"""3D J2000 Keplerian propagation from /v1/catalog node orbital_elements (PHYSICS_SPEC section 3).

Catalog element units: heliocentric parents ('sun') use a in AU; planet-centred parents use km.
period_hours drives the mean motion exactly as the server does: M = M0 + 2*pi*t_hours/T.
"""
from __future__ import annotations

import math

from .constants import AU_KM, SIM_HOURS_PER_TICK


def solve_kepler_e(m: float, e: float, iters: int = 30) -> float:
    m = math.remainder(m, math.tau)
    E = m if e < 0.8 else math.pi
    for _ in range(iters):
        d = (E - e * math.sin(E) - m) / (1.0 - e * math.cos(E))
        E -= d
        if abs(d) < 1e-13:
            break
    return E


def _rot(x_p: float, y_p: float, inc: float, raan: float, argp: float) -> tuple[float, float, float]:
    cO, sO, cw, sw, ci, si = math.cos(raan), math.sin(raan), math.cos(argp), math.sin(argp), math.cos(inc), math.sin(inc)
    return ((cO * cw - sO * sw * ci) * x_p + (-cO * sw - sO * cw * ci) * y_p,
            (sO * cw + cO * sw * ci) * x_p + (-sO * sw + cO * cw * ci) * y_p,
            (sw * si) * x_p + (cw * si) * y_p)


def element_a_km(el: dict) -> float:
    return el["a"] * AU_KM if el.get("parent") == "sun" else el["a"]


def state_in_parent(el: dict, t_hours: float) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """(pos_km, vel_kms) in the parent frame at t_hours."""
    a, e = element_a_km(el), el["e"]
    T = el.get("period_hours") or 0.0
    if T <= 0:  # surface / fixed
        return (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)
    n = math.tau / (T * 3600.0)  # rad/s (server mean motion)
    M = math.radians(el["mean_anomaly_0_deg"]) + math.tau * (t_hours / T)
    E = solve_kepler_e(M, e)
    cE, sE = math.cos(E), math.sin(E)
    b = a * math.sqrt(max(0.0, 1 - e * e))
    x_p, y_p = a * (cE - e), b * sE
    Edot = n / (1 - e * cE)
    vx_p, vy_p = -a * sE * Edot, b * cE * Edot
    inc, raan, argp = (math.radians(el[k]) for k in ("inc_deg", "lon_asc_node_deg", "arg_periapsis_deg"))
    return _rot(x_p, y_p, inc, raan, argp), _rot(vx_p, vy_p, inc, raan, argp)


class Ephemeris:
    """Hierarchical frames: resolves any node to heliocentric J2000 by summing parent chain states."""

    def __init__(self, catalog: dict):
        self.nodes = {n["id"]: n for n in catalog["nodes"]}

    def _parent_body_node(self, parent: str) -> str | None:
        if parent == "sun":
            return None
        return parent if parent in self.nodes else None

    def helio_state(self, node_id: str, tick: float):
        t_h = tick * SIM_HOURS_PER_TICK
        px = py = pz = vx = vy = vz = 0.0
        nid, guard = node_id, 0
        while nid is not None and guard < 8:
            el = self.nodes[nid]["orbital_elements"]
            (x, y, z), (u, v, w) = state_in_parent(el, t_h)
            px, py, pz, vx, vy, vz = px + x, py + y, pz + z, vx + u, vy + v, vz + w
            parent = el.get("parent")
            nxt = self._parent_body_node(parent) if parent else None
            nid = None if nxt == nid else nxt
            guard += 1
        return (px, py, pz), (vx, vy, vz)
