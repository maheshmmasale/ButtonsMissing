"""Universal-variable Lambert solver + porkchop sweep (produces explicit tof_hours for launch_transit)."""
from __future__ import annotations

import math
from dataclasses import dataclass

from .constants import MU, SIM_HOURS_PER_TICK
from .astro import oberth_dv


def _stumpff(z: float) -> tuple[float, float]:
    if z > 1e-6:
        s = math.sqrt(z); return (1 - math.cos(s)) / z, (s - math.sin(s)) / s ** 3
    if z < -1e-6:
        s = math.sqrt(-z); return (math.cosh(s) - 1) / -z, (math.sinh(s) - s) / s ** 3
    return 0.5, 1 / 6


def lambert(r1, r2, tof_s: float, mu: float, prograde: bool = True):
    """Return (v1, v2) km/s for single-revolution transfer (Curtis Alg. 5.2)."""
    n1, n2 = math.sqrt(sum(c * c for c in r1)), math.sqrt(sum(c * c for c in r2))
    cz = r1[0] * r2[1] - r1[1] * r2[0]
    cosd = max(-1.0, min(1.0, sum(a * b for a, b in zip(r1, r2)) / (n1 * n2)))
    dth = math.acos(cosd)
    if (prograde and cz < 0) or (not prograde and cz >= 0):
        dth = math.tau - dth
    A = math.sin(dth) * math.sqrt(n1 * n2 / (1 - cosd))
    if abs(A) < 1e-12:
        raise ValueError("degenerate geometry (180 deg transfer)")

    def y(z):
        C, S = _stumpff(z); return n1 + n2 + A * (z * S - 1) / math.sqrt(C)

    def F(z):
        C, S = _stumpff(z); yy = y(z)
        if yy < 0: return -1e30
        return (yy / C) ** 1.5 * S + A * math.sqrt(yy) - math.sqrt(mu) * tof_s

    lo, hi = -4 * math.pi ** 2, 4 * math.pi ** 2 - 1e-6
    while y(lo) < 0: lo += 0.1
    flo, fhi = F(lo), F(hi)
    if flo * fhi > 0:
        raise ValueError("no single-rev solution for this TOF")
    for _ in range(200):
        mid = 0.5 * (lo + hi); fm = F(mid)
        if flo * fm <= 0: hi, fhi = mid, fm
        else: lo, flo = mid, fm
        if hi - lo < 1e-10: break
    z = 0.5 * (lo + hi); yy = y(z)
    f = 1 - yy / n1; g = A * math.sqrt(yy / mu); gd = 1 - yy / n2
    v1 = tuple((r2[i] - f * r1[i]) / g for i in range(3))
    v2 = tuple((gd * r2[i] - r1[i]) / g for i in range(3))
    return v1, v2


@dataclass
class TransferOption:
    depart_tick: int
    tof_hours: float
    v_inf_depart_kms: float
    v_inf_arrive_kms: float
    dv_eject_ms: float
    dv_capture_ms: float

    @property
    def dv_total_ms(self) -> float:
        return self.dv_eject_ms + self.dv_capture_ms


def porkchop(eph, from_node: str, to_node: str, depart_ticks, tof_hours_list, *,
             depart_body="earth", arrive_body=None, r_park_depart_km=6778.0, r_park_arrive_km=None,
             mu=MU["sun"]):
    """Heliocentric sweep between two bodies; ejection/capture via Oberth patched-conic burns."""
    out = []
    for t0 in depart_ticks:
        r1, vb1 = eph.helio_state(from_node, t0)
        for tof_h in tof_hours_list:
            t1 = t0 + tof_h / SIM_HOURS_PER_TICK
            r2, vb2 = eph.helio_state(to_node, t1)
            try:
                v1, v2 = lambert(r1, r2, tof_h * 3600.0, mu)
            except (ValueError, ZeroDivisionError):
                continue
            vinf1 = math.dist(v1, vb1); vinf2 = math.dist(v2, vb2)
            dv1 = oberth_dv(vinf1, MU[depart_body], r_park_depart_km)
            dv2 = oberth_dv(vinf2, MU[arrive_body], r_park_arrive_km) if arrive_body and r_park_arrive_km else vinf2 * 1000
            out.append(TransferOption(int(t0), float(tof_h), vinf1, vinf2, dv1, dv2))
    return sorted(out, key=lambda o: o.dv_total_ms)
