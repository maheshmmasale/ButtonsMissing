"""Whole-tick transfer planning.

Actions only execute on whole tick boundaries (1 tick = SIM_HOURS_PER_TICK
simulated hours) and delta-v swings strongly with the departure tick, so these
helpers search INTEGER departure ticks only (never fractional).

Units: delta-v in the returned dicts is m/s (porkchop works in km/s and is
converted here); tof_hours in hours; ticks are simulation ticks;
arrive_tick = depart_tick + tof_hours / SIM_HOURS_PER_TICK (float).
"""
import math

from .constants import SIM_HOURS_PER_TICK
from .ephemeris import index_nodes
from .transfer import FRAME_MU, TOF_MAX_H, check_tof_hours, porkchop

G0 = 9.80665


def dv_available_ms(dry_t, prop_t, isp_s):
    """Tsiolkovsky: isp * g0 * ln((dry + prop) / dry), in m/s (masses in t)."""
    if dry_t <= 0 or prop_t < 0 or isp_s <= 0:
        raise ValueError("need dry_t > 0, prop_t >= 0, isp_s > 0")
    return isp_s * G0 * math.log((dry_t + prop_t) / dry_t)


def _oe(index, nid):
    return index[nid]["orbital_elements"]


def _default_tofs(index, from_id, to_id):
    a, b = _oe(index, from_id), _oe(index, to_id)
    pa, pb = a.get("parent"), b.get("parent")
    if pa == pb and pa in FRAME_MU and pa != "sun":
        mu = FRAME_MU[pa]
        sm = 0.5 * (a["a"] + b["a"])
        th = math.pi * math.sqrt(sm ** 3 / mu) / 3600.0
        # fine grid in 0.05 h steps around the Hohmann time
        n0 = int(round(th / 0.05))
        vals = [k * 0.05 for k in range(n0 - 20, n0 + 21)]
    else:
        n = 14
        lo, hi = 24.0, 30000.0
        vals = [lo * (hi / lo) ** (i / (n - 1)) for i in range(n)]
    out = []
    for v in vals:
        try:
            out.append(check_tof_hours(round(v, 4)))
        except ValueError:
            pass
    return out


def plan_transfer(catalog_nodes, from_id, to_id, now_tick, horizon_ticks=40,
                  lead_ticks=2, tof_hours_list=None):
    """Cheapest transfer departing on a whole tick in
    [int(now_tick)+lead_ticks, int(now_tick)+horizon_ticks].

    catalog_nodes: nodes list (prepared catalog, as for transfer.porkchop).
    Returns {"from","to","depart_tick" (int),"tof_hours" (h),
    "dv_eject_ms","dv_capture_ms","dv_total_ms" (m/s),"arrive_tick" (float)}
    or None when no cell solves."""
    base = int(now_tick)
    ticks = list(range(base + int(lead_ticks), base + int(horizon_ticks) + 1))
    if not ticks:
        return None
    if tof_hours_list is None:
        tof_hours_list = _default_tofs(index_nodes(catalog_nodes),
                                       from_id, to_id)
    tofs = [check_tof_hours(t) for t in tof_hours_list]
    try:
        best, _ = porkchop(catalog_nodes, from_id, to_id, ticks, tofs)
    except ValueError:
        return None
    t = int(best["depart_tick"])
    return {"from": from_id, "to": to_id, "depart_tick": t,
            "tof_hours": best["tof_hours"],
            "dv_eject_ms": best["dv_eject"] * 1000.0,
            "dv_capture_ms": best["dv_capture"] * 1000.0,
            "dv_total_ms": best["dv_total"] * 1000.0,
            "arrive_tick": t + best["tof_hours"] / SIM_HOURS_PER_TICK}


def reachable(catalog_nodes, from_id, dv_available_ms, now_tick,
              targets=None, horizon_ticks=40):
    """Plans (see plan_transfer) whose dv_total_ms <= dv_available_ms (m/s),
    cheapest first, each with "margin_ms" = budget - dv_total_ms. Default
    targets: every non-surface node except from_id (unsolvable ones skipped)."""
    if targets is None:
        targets = [n["id"] for n in catalog_nodes
                   if n.get("kind") != "surface" and n["id"] != from_id]
    out = []
    for tid in targets:
        if tid == from_id:
            continue
        try:
            p = plan_transfer(catalog_nodes, from_id, tid, now_tick,
                              horizon_ticks)
        except (ValueError, KeyError, RuntimeError):
            continue
        if p is not None and p["dv_total_ms"] <= dv_available_ms:
            p["margin_ms"] = dv_available_ms - p["dv_total_ms"]
            out.append(p)
    out.sort(key=lambda p: p["dv_total_ms"])
    return out
