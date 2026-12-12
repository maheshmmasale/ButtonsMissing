"""Launch azimuth / plane change (PHYSICS_SPEC section 2) and vis-viva helpers."""
from __future__ import annotations

import math

from .constants import EARTH_SHELLS, V_EQ_EARTH


def evaluate_earth_azimuth(lat_deg: float, min_az_deg: float, max_az_deg: float, target_inc_deg: float,
                           target_v_orb_ms: float = 7668.0) -> tuple[float, float, float]:
    """Scan the corridor (0.25 deg steps) and return (best_az_deg, v_rot_ms, dv_plane_ms) minimising dv_plane - v_rot.

    Golden: (28.57, 35, 120, 51.64) -> (45.0, 288.83, 3.95)
    """
    lat = math.radians(lat_deg)
    best = None
    steps = max(1, int(round((max_az_deg - min_az_deg) * 4)))
    for i in range(steps + 1):
        az = min_az_deg + (max_az_deg - min_az_deg) * (i / steps)
        sin_az = math.sin(math.radians(az))
        inc = math.degrees(math.acos(max(-1.0, min(1.0, math.cos(lat) * sin_az))))
        dv_plane = 2.0 * target_v_orb_ms * math.sin(math.radians(abs(inc - target_inc_deg)) / 2.0)
        v_rot = V_EQ_EARTH * math.cos(lat) * sin_az
        cost = dv_plane - v_rot
        if best is None or cost < best[0]:
            best = (cost, az, v_rot, dv_plane)
    assert best is not None
    return round(best[1], 3), round(best[2], 2), round(best[3], 2)


def best_launch_azimuth(spaceport: dict, target_node: str) -> dict:
    """spaceport = catalog/whoami record (lat_deg, min_azimuth_deg, max_azimuth_deg)."""
    alt_km, a_km, inc = EARTH_SHELLS[target_node]
    v_orb = math.sqrt(398_600.4418 / a_km) * 1000.0
    az, v_rot, dv_plane = evaluate_earth_azimuth(spaceport["lat_deg"], spaceport["min_azimuth_deg"],
                                                 spaceport["max_azimuth_deg"], inc, v_orb)
    return {"target_node": target_node, "launch_azimuth_deg": az, "v_rot_ms": v_rot, "dv_plane_ms": dv_plane,
            "target_alt_m": alt_km * 1000.0}


def apsides(r_m: float, body_radius_m: float, mu: float, v_r: float, v_t: float) -> tuple[float, float, float]:
    """(apoapsis_alt_m, periapsis_alt_m, ecc) from raw kinematics (PHYSICS_SPEC 4.1)."""
    energy = 0.5 * (v_r * v_r + v_t * v_t) - mu / r_m
    h = r_m * v_t
    ecc = math.sqrt(max(0.0, 1.0 + 2.0 * energy * h * h / (mu * mu)))
    if energy >= 0:
        return math.inf, r_m - body_radius_m, ecc
    a = -mu / (2.0 * energy)
    return a * (1 + ecc) - body_radius_m, a * (1 - ecc) - body_radius_m, ecc


def hohmann_dv(mu_km3s2: float, r1_km: float, r2_km: float) -> tuple[float, float, float]:
    """(dv1, dv2, tof_hours) for a coplanar Hohmann transfer, m/s."""
    a = 0.5 * (r1_km + r2_km)
    v1 = math.sqrt(mu_km3s2 / r1_km); v2 = math.sqrt(mu_km3s2 / r2_km)
    vp = math.sqrt(mu_km3s2 * (2 / r1_km - 1 / a)); va = math.sqrt(mu_km3s2 * (2 / r2_km - 1 / a))
    tof_h = math.pi * math.sqrt(a ** 3 / mu_km3s2) / 3600.0
    return abs(vp - v1) * 1000.0, abs(v2 - va) * 1000.0, tof_h


def oberth_dv(v_inf_kms: float, mu_km3s2: float, r_park_km: float) -> float:
    v_circ = math.sqrt(mu_km3s2 / r_park_km)
    return (math.sqrt(v_inf_kms ** 2 + 2.0 * v_circ ** 2) - v_circ) * 1000.0
