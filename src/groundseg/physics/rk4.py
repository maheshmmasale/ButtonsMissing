"""Local 0.5 s polar 2D RK4 flight twin (PHYSICS_SPEC section 4) for ascent dispersion sweeps.

Implements: elevation-shifted atmosphere, jet-stream wind, fairing drag model incl. transonic/supersonic Cd,
nozzle back-pressure, 0.32 deep-throttle floor, staging, fairing jettison, RUD limits and orbit-insertion criteria.
Unknowns vs. the server (staging bookkeeping, fairing mass) are parameters: calibrate with one HITL trace.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

from ..physics.astro import apsides
from ..physics.constants import BODIES, G0, PROPELLANTS

MU_E = 3.986004418e14


@dataclass
class Stage:
    name: str
    propellant: str
    prop_t: float
    engines: int
    thrust_kn_per_engine: float
    eps: float
    reusable: bool = False
    dry_t: float = 0.0  # 0 -> physical floor

    def dry_mass(self) -> float:
        if self.dry_t > 0:
            return self.dry_t
        _, tank_frac, _ = PROPELLANTS[self.propellant]
        F = self.engines * self.thrust_kn_per_engine
        if self.propellant == "lh2_ntp":
            m_eng = 3.2 + F / 95
        elif self.propellant == "xenon_hall":
            m_eng = 0.8 + 0.45 * F
        else:
            m_eng = max(F / 1150.0, 0.08 * self.engines)
        m_reu = min(4.5, 0.6 + 0.012 * self.prop_t) if self.reusable else 0.0
        return max(0.6, self.prop_t * tank_frac + m_eng + 0.004 * (self.eps - 8) + m_reu + 0.45)

    def isp_vac(self) -> float:
        base = PROPELLANTS[self.propellant][0]
        eps_norm = min(1.0, max(0.0, math.log(self.eps / 8.0) / math.log(15.0)))
        return base * (0.91 + 0.13 * eps_norm)


@dataclass
class Vehicle:
    stages: list[Stage]
    fairing_d: float = 4.8
    fairing_l: float = 12.5
    fairing_t: float = 2.0          # ASSUMPTION - calibrate
    max_q_pa: float = 54_000.0
    payload_t: float = 0.0


def starter_lifter(payload_t: float = 0.0) -> Vehicle:
    return Vehicle([Stage("Booster-S1", "methalox", 410.0, 9, 890.0, 16.0, reusable=True),
                    Stage("Upper-S2", "hydrolox", 110.0, 2, 580.0, 78.0)], payload_t=payload_t)


@dataclass
class Env:
    lat_deg: float = 0.05
    elevation_m: float = 22.0
    azimuth_deg: float = 90.0
    target_alt_m: float = 400_000.0
    live_wind_shear_ms: float = 0.0
    atm_disp: float = 1.0
    thrust_disp: float = 1.0
    wind_disp: float = 0.0

    @staticmethod
    def dispersed(seed: int, **kw) -> "Env":
        rng = random.Random(seed)
        e = Env(**kw)
        e.atm_disp = rng.uniform(0.985, 1.015)
        e.thrust_disp = rng.uniform(0.990, 1.010)
        e.wind_disp = rng.uniform(-1.0, 1.0)
        return e


@dataclass
class FlightResult:
    outcome: str
    reason: str
    t: float
    apo_m: float
    peri_m: float
    ecc: float
    peak_q: float
    peak_g: float
    prop_left_t: float
    s1_fuel_at_sep_t: float | None
    trace: list = field(default_factory=list)


def _atm(h_asl: float, disp: float, b=BODIES["earth"]):
    top = b["atm_top_km"] * 1000.0
    if h_asl >= top or b["rho0"] == 0:
        return 0.0, 0.0, 300.0
    H = (1.04 if h_asl < 12_000 else 0.90) * b["H"]
    tau = min(1.0, max(0.0, (top - h_asl) / 6000.0))
    dec = math.exp(-h_asl / H) * tau * disp
    T = max(190.0, b["temp0"] - 0.0055 * min(h_asl, 12_000.0))
    return b["rho0"] * dec, b["p0"] * dec, max(180.0, math.sqrt(b["gamma_r"] * T))


def _wind(h_asl: float, env: Env, top=110_000.0) -> float:
    z = (h_asl - 11_500.0) / 4_200.0
    if env.live_wind_shear_ms:
        sign = -1.0 if env.wind_disp < -0.15 else 1.0
        fade = min(1.0, max(0.0, (top - h_asl) / 35_000.0))
        return sign * env.live_wind_shear_ms * (0.32 + 0.68 * math.exp(-0.5 * z * z)) * fade * (1 + 0.10 * env.wind_disp)
    return env.wind_disp * 26.0 * math.exp(-0.5 * z * z)


def simulate_ascent(step, veh: Vehicle, env: Env, max_t: float = 1400.0, keep_trace: bool = False) -> FlightResult:
    R = BODIES["earth"]["R_km"] * 1000.0
    lat = math.radians(env.lat_deg)
    v_rot = 465.1 * math.cos(lat) * math.sin(math.radians(env.azimuth_deg))
    r, th, vr, vt = R + env.elevation_m, 0.0, 0.0, v_rot
    st = [dict(prop=s.prop_t, dry=s.dry_mass(), isp=s.isp_vac(), F=s.engines * s.thrust_kn_per_engine * 1000.0,
               n=s.engines, eps=s.eps, vac=s.propellant in ("lh2_ntp", "xenon_hall")) for s in veh.stages]
    idx, fairing, mem = 0, True, {}
    max_q_lim = veh.max_q_pa
    peak_q = peak_g = 0.0
    s1_sep_fuel = None
    t, dt = 0.0, 0.5
    trace = []
    min_peri = BODIES["earth"]["min_peri_km"] * 1000.0
    tgt_alt = max(env.target_alt_m, 145_000.0)

    def mass():
        m = sum(s["dry"] + s["prop"] for s in st[idx:]) + veh.payload_t + (veh.fairing_t if fairing else 0.0)
        return m * 1000.0

    while t < max_t:
        alt = r - R
        h_asl = max(0.0, alt) + max(0.0, env.elevation_m)
        rho, p_amb, a_s = _atm(h_asl, env.atm_disp)
        v_air_t = vt - v_rot * (r / R) - _wind(h_asl, env)
        v_air = math.hypot(vr, v_air_t)
        mach = v_air / a_s
        q = 0.5 * rho * v_air * v_air
        fpa = math.atan2(vr, v_air_t) if v_air > 15 else math.pi / 2
        s = st[idx]
        eps_norm = min(1.0, max(0.0, math.log(s["eps"] / 8.0) / math.log(15.0)))
        loss = min(0.72, max(0.0, (p_amb / 101_325.0) * (0.045 + 0.0072 * s["eps"])))
        eta = max(0.20, 1.0 - loss)
        F_max = s["F"] * eta * env.thrust_disp
        m_kg = mass()
        apo, peri, ecc = apsides(r, R, MU_E, vr, vt)
        telem = {"phase": "ascent", "body_id": "earth", "t": t, "alt_m": alt, "r_m": r, "body_radius_m": R,
                 "body_mu_m3_s2": MU_E, "body_g_ms2": G0, "gravity_ms2": G0, "local_g_ms2": MU_E / r ** 2,
                 "rot_vel_ms": v_rot, "target_alt_m": env.target_alt_m, "downrange_m": th * R,
                 "v_radial_ms": vr, "v_tangential_ms": vt, "v_rel_tangential_ms": v_air_t, "v_air_ms": v_air,
                 "speed_ms": math.hypot(vr, vt), "orbital_speed_ms": math.hypot(vr, vt), "mach": mach,
                 "dyn_pressure_pa": q, "max_q_limit_pa": max_q_lim, "atm_pressure_pa": p_amb,
                 "mass_t": m_kg / 1000.0, "stage_idx": idx, "stage_fuel_t": s["prop"], "engine_count": s["n"],
                 "single_engine_thrust_kn": s["F"] / s["n"] / 1000.0, "min_throttle": 0.32,
                 "max_thrust_kn": F_max / 1000.0, "isp_eff_s": s["isp"] * eta, "nozzle_eps": s["eps"],
                 "fairing_attached": fairing, "wind_shear_ms": env.live_wind_shear_ms, "g_load": 0.0,
                 "aoa_deg": 0.0, "heat_flux_wm2": 0.0}
        try:
            cmd = step(telem, mem) or {}
        except Exception as exc:  # noqa: BLE001
            return FlightResult("vm_error", repr(exc), t, apo, peri, ecc, peak_q, peak_g, 0, s1_sep_fuel, trace)
        thr = float(cmd.get("throttle", 0.0))
        pitch = math.radians(_clamp(float(cmd.get("pitch_deg", 90.0)), -90.0, 90.0))
        if thr < 0.01:
            # SECO: evaluate orbit insertion
            if alt > 0 and peri >= min_peri and ecc < 0.22 and apo < 4 * tgt_alt:
                return FlightResult("orbit_achieved", "SECO in valid orbit", t, apo, peri, ecc, peak_q, peak_g,
                                    sum(x["prop"] for x in st[idx:]), s1_sep_fuel, trace)
            if t > 5.0:
                return FlightResult("failed_orbit", f"SECO outside envelope apo={apo/1e3:.0f}km peri={peri/1e3:.0f}km e={ecc:.3f}",
                                    t, apo, peri, ecc, peak_q, peak_g, 0, s1_sep_fuel, trace)
        if cmd.get("fairing_jettison") and fairing:
            fairing = False
            if h_asl < 110_000.0:
                max_q_lim = 14_000.0
        if cmd.get("stage_sep") and idx < len(st) - 1:
            if idx == 0:
                s1_sep_fuel = st[0]["prop"]
            idx += 1
            continue
        if s["vac"] and p_amb > 1000 and thr > 0:
            return FlightResult("rud", "rud_engine_atmospheric_block", t, apo, peri, ecc, peak_q, peak_g, 0, s1_sep_fuel, trace)
        F = 0.0
        if thr >= 0.01 and s["prop"] > 0:
            F = F_max * _clamp(thr, 0.32, 1.0) * (min(cmd.get("active_engines", s["n"]), s["n"]) / s["n"])
        mdot = F / (s["isp"] * eta * G0) if F > 0 else 0.0
        # drag
        A = math.pi * (max(1.0, veh.fairing_d) / 2) ** 2
        f = _clamp(veh.fairing_l / veh.fairing_d, 1.5, 12.0) if fairing else 2.8
        cd = _clamp(0.34 / math.sqrt(f), 0.14, 0.34) + 0.28 * math.exp(-((mach - 1.05) / 0.32) ** 2)
        if mach > 1.25:
            cd += 0.13 / math.sqrt(max(0.3, mach * mach - 0.85))
        cd *= 1.0 if fairing else 2.75
        D = q * cd * A
        aoa = min(math.pi, abs(pitch - fpa)) if v_air > 40 else 0.0
        peak_q = max(peak_q, q)
        # RUD checks
        if q > max_q_lim:
            return FlightResult("rud", f"max-Q exceeded {q:.0f} > {max_q_lim:.0f}", t, apo, peri, ecc, peak_q, peak_g, 0, s1_sep_fuel, trace)
        if q > 5000 and q * math.sin(aoa) > 0.30 * max_q_lim:
            return FlightResult("rud", f"aero load q*sin(aoa)={q*math.sin(aoa):.0f}", t, apo, peri, ecc, peak_q, peak_g, 0, s1_sep_fuel, trace)
        g_load = (F + D) / m_kg / G0
        peak_g = max(peak_g, g_load)
        if g_load > 13.0:
            return FlightResult("rud", f"axial load {g_load:.1f} g", t, apo, peri, ecc, peak_q, peak_g, 0, s1_sep_fuel, trace)
        Dr = -D * (vr / v_air) if v_air > 1e-6 else 0.0
        Dt = -D * (v_air_t / v_air) if v_air > 1e-6 else 0.0
        Fr, Ft = F * math.sin(pitch), F * math.cos(pitch)

        def deriv(rr, vvr, vvt):
            return (vvr, vvt / rr - v_rot / R, (Fr + Dr) / m_kg - MU_E / rr ** 2 + vvt ** 2 / rr,
                    (Ft + Dt) / m_kg - vvr * vvt / rr)
        k1 = deriv(r, vr, vt)
        k2 = deriv(r + 0.5 * dt * k1[0], vr + 0.5 * dt * k1[2], vt + 0.5 * dt * k1[3])
        k3 = deriv(r + 0.5 * dt * k2[0], vr + 0.5 * dt * k2[2], vt + 0.5 * dt * k2[3])
        k4 = deriv(r + dt * k3[0], vr + dt * k3[2], vt + dt * k3[3])
        r += dt / 6 * (k1[0] + 2 * k2[0] + 2 * k3[0] + k4[0])
        th += dt / 6 * (k1[1] + 2 * k2[1] + 2 * k3[1] + k4[1])
        vr += dt / 6 * (k1[2] + 2 * k2[2] + 2 * k3[2] + k4[2])
        vt += dt / 6 * (k1[3] + 2 * k2[3] + 2 * k3[3] + k4[3])
        s["prop"] = max(0.0, s["prop"] - mdot * dt / 1000.0)
        if keep_trace and int(t * 2) % 20 == 0:
            trace.append((round(t, 1), round(alt), round(vr), round(vt), round(q), round(math.degrees(pitch), 1), idx, round(s["prop"], 1)))
        if r < R - 100:
            return FlightResult("rud", "impact", t, apo, peri, ecc, peak_q, peak_g, 0, s1_sep_fuel, trace)
        t += dt
    apo, peri, ecc = apsides(r, R, MU_E, vr, vt)
    return FlightResult("timeout", "no SECO commanded", t, apo, peri, ecc, peak_q, peak_g, 0, s1_sep_fuel, trace)


def _clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x
