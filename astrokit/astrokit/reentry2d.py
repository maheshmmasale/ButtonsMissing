"""Local twin of the Space Race atmospheric_reentry phase (0.5 s polar RK4).

Implements /docs/physics 4.1-4.3 for atmospheric_reentry: the polar state
(r, theta, v_r, v_t) of flight2d with the rotating-frame theta term, the
same barometric atmosphere and jet-stream wind (flight2d.atmosphere /
wind_ms), and the reentry model:

    R_n = max(0.5, 0.45 * D_shield),  A_s = pi * (D_shield / 2)^2
    q_conv = k_SG * sqrt(rho / R_n) * v_air^3                (Sutton-Graves)
    q_rad  = 1.6e4 * (rho / 0.002)^1.2 * ((v_air - 8500) / 1800)^5
             * min(4, R_n)                 for v_air > 9500  (Tauber-Sutton)
    dm_abl/dt = (q_dot - 140000) * A_s / 1.8e7 kg/s     for q_dot > 140 kW/m^2
    burn-through RUD: ablator_remaining_t <= 0 while q_dot > 220 kW/m^2
    C_D_belly = 1.35 + 0.95 * |aoa_cmd_deg| / 30
    L_vert = D * (L/D)_max * (aoa_cmd_deg / 30) * cos(bank_deg)
    limits: load <= 14.5 g, touchdown v_surface_ms <= 8.0 m/s,
            parachutes alone land <= 14.0 t on Earth/Venus, 0 t on Mars.

Your `step(telem, mem)` gets the /docs/flight-vm telem keys every 0.5 s and
returns {"aoa_cmd_deg", "bank_deg", "throttle"?, "active_engines"?}.

Where the docs are silent, this module makes these choices (check them with
one HITL run before trusting margins):
  * Entry interface: altitude entry_alt_m = atm_top_m (110 km on Earth;
    the density there is exactly 0 because of the 6 km top taper).
    entry_speed_ms is the *inertial* speed (v_r = v sin(fpa),
    v_t = v cos(fpa)), default 1.03 * v_circ from the planetary table;
    entry_fpa_deg default -3.5. The atmosphere co-rotates with v_rot_ms
    (default 0.0, i.e. a non-rotating atmosphere; pass e.g.
    465.1 * cos(lat) * sin(az) for an eastbound Earth entry).
  * Drag D = 0.5 * rho * v_air^2 * C_D_belly * A_s (A_ref = A_s, the shield
    disk), along -v_air. Lift is L_vert, perpendicular to v_air in the
    vertical plane on the "up" side. The out-of-plane lift D * L/D *
    (aoa/30) * sin(bank) is not modelled (2D: no crossrange, and it is not
    counted in g_load).
  * g_load = |drag + L_vert + chute drag + thrust| / (m * g0), the 2D
    accelerometer reading (same definition as flight2d).
  * q_dot = q_conv + q_rad (heat_flux_wm2); ablated mass leaves the vehicle
    (mass_t falls with ablator_remaining_t). Every force, heating and
    ablation term is re-evaluated in each RK4 stage.
  * Wind: the ascent jet-stream model applies (live_wind_shear_ms /
    wind_disp), unlike booster recovery which has no wind term.
  * Parachutes (has_chutes, docs give only the 14 t limit): deploy
    automatically, once, when alt < 7,000 m and Mach < 0.8. The canopy
    inflates linearly over 6 s and its drag is reefed to <= 4 g. The full
    canopy's C_D*A is sized so that chute_max_mass_t descends at 7.5 m/s at
    sea level: CdA = 2 * g0 * m_max / (rho0 * 7.5^2) (about 3,500 m^2 on
    Earth). On Mars chute_max_mass_t = 0, so the chute does nothing and
    chutes_deployed stays False. Heavier vehicles land faster than 8 m/s
    under the canopy and need retro-propulsion.
  * Retro-propulsion (optional `stage`, a StageSpec): thrust acts along
    -v_air (the reentry command has no pitch), or radially up below
    1 m/s air speed. Backpressure, the 0.32 throttle floor, thrust_disp and
    the vacuum-only engine block apply as in ascent.
  * mass_t is the total vehicle mass at entry interface, including the
    ablator and the retro stage (dry + propellant).
  * Outcomes end the flight: "rud_g_load", "rud_burn_through",
    "rud_engine_atmospheric_block", "skip_out" (climbs 1 km above the entry
    altitude), touchdown -> "landed" (<= 8.0 m/s) or "hard_landing".
    The envelope is checked at the start of every step (with the new
    command) and at the end.
"""
import math
import sys

from .constants import BODIES, G0
from .rocket import validate_stage, backpressure_eta, THROTTLE_FLOOR
from .flight2d import (DT, atmosphere, wind_ms, apsides, load_vm_script,
                       dispersion_cases)

MAX_G = 14.5
MAX_TOUCHDOWN_MS = 8.0
ABLATION_ONSET_WM2 = 140000.0
BURN_THROUGH_WM2 = 220000.0
ABLATION_ENERGY_JKG = 1.8e7
CHUTE_LIMIT_T = {"earth": 14.0, "venus": 14.0, "mars": 0.0}
CHUTE_DEPLOY_ALT_M = 7000.0
CHUTE_DEPLOY_MACH = 0.8
CHUTE_INFLATE_S = 6.0
CHUTE_REEF_G = 4.0
CHUTE_DESIGN_MS = 7.5
SKIP_MARGIN_M = 1000.0

__all__ = ["fly_reentry", "entry_corridor", "sweep_reentry",
           "validate_heatshield", "nose_radius_m", "shield_area_m2",
           "convective_heat_wm2", "radiative_heat_wm2", "ablation_rate_kgs",
           "cd_belly", "lift_vertical_n", "chute_cda_m2", "default_entry",
           "dispersion_cases"]


# ---------------------------------------------------------------- formulas

def validate_heatshield(spec):
    """Check a HeatshieldSpec (/docs/actions). Returns a filled-in copy."""
    s = {"diameter_m": 0.0, "ablator_mass_t": 0.0, "lift_to_drag": 0.0,
         "has_chutes": False}
    s.update(spec or {})
    for k in ("diameter_m", "ablator_mass_t", "lift_to_drag"):
        s[k] = float(s[k])
        if s[k] != s[k] or s[k] < 0.0:
            raise ValueError("heatshield %s must be >= 0, got %r" % (k, s[k]))
    if s["lift_to_drag"] > 0.65:
        raise ValueError("heatshield lift_to_drag must be 0..0.65, got %r"
                         % s["lift_to_drag"])
    s["has_chutes"] = bool(s["has_chutes"])
    return s


def nose_radius_m(diameter_m):
    """R_n = max(0.5, 0.45 * D_shield)."""
    return max(0.5, 0.45 * diameter_m)


def shield_area_m2(diameter_m):
    """A_s = pi * (D_shield / 2)^2."""
    return math.pi * (diameter_m / 2.0) ** 2


def convective_heat_wm2(rho, v_air, r_n, k_sg=BODIES["earth"]["k_sg"]):
    """Sutton-Graves q_conv = k_SG * sqrt(rho / R_n) * v_air^3."""
    if rho <= 0.0:
        return 0.0
    return k_sg * math.sqrt(rho / r_n) * v_air ** 3


def radiative_heat_wm2(rho, v_air, r_n):
    """Tauber-Sutton q_rad (0 at v_air <= 9500 m/s)."""
    if v_air <= 9500.0 or rho <= 0.0:
        return 0.0
    return (1.6e4 * (rho / 0.002) ** 1.2 * ((v_air - 8500.0) / 1800.0) ** 5
            * min(4.0, r_n))


def ablation_rate_kgs(q_dot, area_m2):
    """dm_abl/dt = (q_dot - 140000) * A_s / 1.8e7 kg/s above 140 kW/m^2."""
    if q_dot <= ABLATION_ONSET_WM2:
        return 0.0
    return (q_dot - ABLATION_ONSET_WM2) * area_m2 / ABLATION_ENERGY_JKG


def cd_belly(aoa_cmd_deg):
    """C_D_belly = 1.35 + 0.95 * |aoa_cmd_deg| / 30."""
    return 1.35 + 0.95 * abs(aoa_cmd_deg) / 30.0


def lift_vertical_n(drag_n, lift_to_drag, aoa_cmd_deg, bank_deg):
    """L_vert = D * (L/D)_max * (aoa_cmd_deg / 30) * cos(bank_deg)."""
    return (drag_n * lift_to_drag * (aoa_cmd_deg / 30.0)
            * math.cos(math.radians(bank_deg)))


def chute_limit_t(body, has_chutes):
    """chute_max_mass_t: 14 t on Earth/Venus, 0 t on Mars (and airless)."""
    return CHUTE_LIMIT_T.get(body, 0.0) if has_chutes else 0.0


def chute_cda_m2(body, has_chutes):
    """Full-canopy C_D*A (assumption): chute_max_mass_t falls at 7.5 m/s at
    sea level."""
    b = BODIES[body]
    m_max = chute_limit_t(body, has_chutes)
    if m_max <= 0.0 or b["rho0"] <= 0.0:
        return 0.0
    return 2.0 * b["g0"] * m_max * 1000.0 / (b["rho0"] * CHUTE_DESIGN_MS ** 2)


def default_entry(body="earth"):
    """(entry_speed_ms, entry_fpa_deg, entry_alt_m) the stand defaults to
    (speed and fpa from /docs/flight-vm; the altitude is our assumption)."""
    b = BODIES[body]
    return 1.03 * b["v_circ_ms"], -3.5, b["atm_top_km"] * 1000.0


# ---------------------------------------------------------------- flight

class _Reentry:
    def __init__(self, body, mass_t, shield, stage, v_rot_ms, atm_disp,
                 thrust_disp, wind_disp, live_shear_ms):
        if body not in BODIES:
            raise ValueError("unknown body %r" % body)
        b = BODIES[body]
        self.body, self.b = body, b
        self.R = b["radius_km"] * 1000.0
        self.mu = b["mu"] * 1e9
        self.atm_top = b["atm_top_km"] * 1000.0
        self.v_rot = v_rot_ms
        self.atm_disp, self.thrust_disp = atm_disp, thrust_disp
        self.wind_disp, self.live_shear = wind_disp, live_shear_ms
        self.shield = shield
        self.r_n = nose_radius_m(shield["diameter_m"])
        self.a_s = shield_area_m2(shield["diameter_m"])
        self.ld = shield["lift_to_drag"]
        self.k_sg = b["k_sg"]
        self.chute_max_t = chute_limit_t(body, shield["has_chutes"])
        self.chute_cda = chute_cda_m2(body, shield["has_chutes"])
        self.chute_frac = 0.0       # canopy inflation 0..1 (held per step)
        self.stage = stage
        self.fuel_t = stage["propellant_mass_t"] if stage else 0.0
        self.m0_t = mass_t

    def aero(self, r, vr, vt):
        rho, p, a_snd, h = atmosphere(r - self.R, self.body, 0.0,
                                      self.atm_disp)
        w = wind_ms(h, self.body, self.live_shear, self.wind_disp) \
            if h < self.atm_top else 0.0
        v_air_t = vt - self.v_rot * (r / self.R) - w
        v_air = math.hypot(vr, v_air_t)
        q_conv = convective_heat_wm2(rho, v_air, self.r_n, self.k_sg)
        q_rad = radiative_heat_wm2(rho, v_air, self.r_n)
        return {"rho": rho, "p": p, "a": a_snd, "h": h, "wind": w,
                "v_air_t": v_air_t, "v_air": v_air, "mach": v_air / a_snd,
                "q": 0.5 * rho * v_air * v_air, "q_conv": q_conv,
                "q_rad": q_rad, "q_dot": q_conv + q_rad}

    def engine(self, p_amb, throttle, active):
        """(thrust N, mdot kg/s, Isp_eff s, F_max N)."""
        s = self.stage
        if not s:
            return 0.0, 0.0, 0.0, 0.0
        eta = backpressure_eta(p_amb, s["nozzle_expansion_ratio"])
        f_max = (s["engine_count"] * s["thrust_per_engine_kn"] * 1000.0
                 * eta * self.thrust_disp)
        isp = s["isp_vac_s"] * eta
        if throttle <= 0.0 or self.fuel_t <= 0.0:
            return 0.0, 0.0, isp, f_max
        f = f_max * min(1.0, max(THROTTLE_FLOOR, throttle)) \
            * (active / float(s["engine_count"]))
        return f, f / (isp * G0), isp, f_max

    def forces(self, y, cmd, burn_frac=1.0):
        """Non-gravitational force (F_r, F_t) N, mass flow terms and the aero
        dict for state y = [r, theta, v_r, v_t, m, ablator_kg]."""
        r, _, vr, vt, m, abl = y
        ae = self.aero(r, vr, vt)
        v = ae["v_air"]
        drag = ae["q"] * cd_belly(cmd["aoa_cmd_deg"]) * self.a_s
        lift = lift_vertical_n(drag, self.ld, cmd["aoa_cmd_deg"],
                               cmd["bank_deg"])
        chute = 0.0
        if self.chute_frac > 0.0:
            chute = min(ae["q"] * self.chute_cda * self.chute_frac,
                        CHUTE_REEF_G * m * G0)
        f, mdot, _, _ = self.engine(ae["p"], cmd["throttle"],
                                    cmd["active_engines"])
        f *= burn_frac
        mdot *= burn_frac
        if v > 1e-6:
            ur, ut = vr / v, ae["v_air_t"] / v
        else:
            ur, ut = -1.0, 0.0
        # "up" normal to v_air in the vertical plane (radial part >= 0)
        nr, nt = (ut, -ur) if ut >= 0.0 else (-ut, ur)
        fr = -(drag + chute) * ur + lift * nr
        ft = -(drag + chute) * ut + lift * nt
        if f > 0.0:
            if v > 1.0:
                fr -= f * ur
                ft -= f * ut
            else:
                fr += f
        abl_rate = ablation_rate_kgs(ae["q_dot"], self.a_s) if abl > 0 else 0.0
        return fr, ft, mdot, abl_rate, ae, (drag, lift, chute, f)

    def deriv(self, y, cmd, burn_frac):
        r, _, vr, vt, m, _ = y
        fr, ft, mdot, abl_rate, _, _ = self.forces(y, cmd, burn_frac)
        return [vr,
                vt / r - self.v_rot / self.R,
                fr / m - self.mu / (r * r) + vt * vt / r,
                ft / m - vr * vt / r,
                -mdot - abl_rate,
                -abl_rate]

    def envelope(self, y, cmd):
        fr, ft, mdot, abl_rate, ae, parts = self.forces(y, cmd)
        m = y[4]
        g_load = math.hypot(fr, ft) / m / G0
        info = dict(ae, g_load=g_load, drag=parts[0], lift=parts[1],
                    chute=parts[2], thrust=parts[3], abl_rate=abl_rate)
        _, _, isp, f_max = self.engine(ae["p"], 0.0, 1)
        info["isp"], info["f_max"] = isp, f_max
        rud = None
        if g_load > MAX_G:
            rud = "rud_g_load"
        elif y[5] <= 0.0 and ae["q_dot"] > BURN_THROUGH_WM2:
            rud = "rud_burn_through"
        elif (parts[3] > 0.0 and self.stage and self.stage["vacuum_only"]
              and ae["p"] > 1000.0):
            rud = "rud_engine_atmospheric_block"
        return info, rud

    def telem(self, t, y, info, cmd):
        r, th, vr, vt, m, abl = y
        R, mu = self.R, self.mu
        s = self.stage
        v_rel_t = vt - self.v_rot * (r / R)
        v_surf = math.hypot(vr, v_rel_t)
        n_eng = s["engine_count"] if s else 0
        return {
            "phase": "atmospheric_reentry", "body_id": self.body, "t": t,
            "alt_m": r - R, "r_m": r, "body_radius_m": R,
            "body_mu_m3_s2": mu, "body_g_ms2": self.b["g0"],
            "gravity_ms2": self.b["g0"], "local_g_ms2": mu / (r * r),
            "rot_vel_ms": self.v_rot, "escape_vel_ms": math.sqrt(2 * mu / r),
            "target_alt_m": 0.0, "downrange_m": th * R, "pad_error_m": 0.0,
            "v_radial_ms": vr, "v_tangential_ms": vt,
            "v_rel_tangential_ms": v_rel_t, "v_surface_ms": v_surf,
            "v_air_ms": info["v_air"], "wind_shear_ms": info["wind"],
            "orbital_speed_ms": math.hypot(vr, vt), "speed_ms": v_surf,
            "mach": info["mach"], "dyn_pressure_pa": info["q"],
            "max_q_limit_pa": 0.0, "aoa_deg": cmd["aoa_cmd_deg"],
            "atm_pressure_pa": info["p"], "heat_flux_wm2": info["q_dot"],
            "convective_heat_wm2": info["q_conv"],
            "radiative_heat_wm2": info["q_rad"],
            "ablator_remaining_t": max(0.0, abl) / 1000.0,
            "g_load": info["g_load"], "mass_t": m / 1000.0,
            "stage_idx": 0, "stage_fuel_t": self.fuel_t,
            "engine_count": n_eng,
            "single_engine_thrust_kn": (info["f_max"] / 1000.0 / n_eng
                                        if n_eng else 0.0),
            "min_throttle": THROTTLE_FLOOR,
            "max_thrust_kn": info["f_max"] / 1000.0,
            "isp_eff_s": info["isp"],
            "nozzle_eps": s["nozzle_expansion_ratio"] if s else 0.0,
            "fairing_attached": False,
            "max_touchdown_speed_ms": MAX_TOUCHDOWN_MS,
            "chutes_deployed": self.chute_frac > 0.0,
            "chute_max_mass_t": self.chute_max_t,
            "terrain_slope_deg": 0.0, "boulder_hazard": 0.0,
        }


def _validate_cmd(cmd, n_engines):
    """Normalise a step() return value -> (cmd, error, warning)."""
    if not isinstance(cmd, dict):
        return None, "step() must return a dict, got %r" % (cmd,), None
    warn = None
    try:
        aoa = float(cmd.get("aoa_cmd_deg", 0.0))
        bank = float(cmd.get("bank_deg", 0.0))
        thr = float(cmd.get("throttle", 0.0))
    except (TypeError, ValueError):
        return None, "aoa_cmd_deg/bank_deg/throttle must be numbers", None
    if aoa != aoa or bank != bank or thr != thr:
        return None, "aoa_cmd_deg/bank_deg/throttle is NaN", None
    if not -30.0 <= aoa <= 30.0:
        return None, "aoa_cmd_deg %r outside -30..30" % aoa, None
    if not -180.0 <= bank <= 180.0:
        return None, "bank_deg %r outside -180..180" % bank, None
    if not 0.0 <= thr <= 1.0:
        return None, "throttle %r outside 0.0 | 0.32..1.0" % thr, None
    if 0.0 < thr < THROTTLE_FLOOR:
        warn = "throttle %.3f below the 0.32 floor (clamped up)" % thr
    if thr > 0.0 and n_engines == 0:
        warn = "throttle commanded but the vehicle has no retro stage"
        thr = 0.0
    act = cmd.get("active_engines", max(1, n_engines))
    if n_engines and not (isinstance(act, int) and not isinstance(act, bool)
                          and 1 <= act <= n_engines):
        return None, "active_engines %r outside 1..%d" % (act, n_engines), None
    return {"aoa_cmd_deg": aoa, "bank_deg": bank, "throttle": thr,
            "active_engines": act if n_engines else 1}, None, warn


def fly_reentry(step, mass_t, heatshield, body="earth", entry_speed_ms=None,
                entry_fpa_deg=-3.5, entry_alt_m=None, stage=None,
                v_rot_ms=0.0, atm_disp=1.0, thrust_disp=1.0, wind_disp=0.0,
                live_wind_shear_ms=0.0, max_time_s=4000.0,
                stop_below_speed_ms=None, record_every=None, count_ops=False):
    """Fly an atmospheric_reentry `step` (function, path or source).

    mass_t      total mass at entry interface (incl. ablator and retro stage)
    heatshield  HeatshieldSpec {"diameter_m", "ablator_mass_t",
                "lift_to_drag", "has_chutes"}
    stage       optional retro-propulsion StageSpec (thrust along -v_air)
    stop_below_speed_ms  end early (outcome "stopped") once v_air drops
                below this inside the atmosphere (for corridor sweeps)

    Returns a dict:
      outcome      "landed" | "hard_landing" | "rud_g_load" |
                   "rud_burn_through" | "rud_engine_atmospheric_block" |
                   "skip_out" | "script_error" | "timeout" | "stopped"
      t, peak_g, peak_heat_wm2, peak_conv_wm2, peak_rad_wm2, peak_q_pa,
      ablator_used_t, ablator_remaining_t, ablator_margin (remaining /
      initial), touchdown_speed_ms, downrange_m, propellant_used_t,
      chute_deploy_alt_m, final_mass_t, warnings, error, history,
      max_ops_step (Python line events per step if count_ops)
    """
    if isinstance(step, str):
        step = load_vm_script(step)
    shield = validate_heatshield(heatshield)
    st = validate_stage(stage, 1) if stage else None
    b = BODIES[body]
    v0, fpa0, h0 = default_entry(body)
    if entry_speed_ms is None:
        entry_speed_ms = v0
    if entry_alt_m is None:
        entry_alt_m = h0
    if not 100.0 <= entry_speed_ms <= 30000.0:
        raise ValueError("entry_speed_ms must be 100..30000")
    if not -89.0 <= entry_fpa_deg <= -0.1:
        raise ValueError("entry_fpa_deg must be -89..-0.1")
    fixed_t = shield["ablator_mass_t"] + (
        st["dry_mass_t"] + st["propellant_mass_t"] if st else 0.0)
    if mass_t < fixed_t:
        raise ValueError("mass_t %.3f is less than ablator + retro stage "
                         "(%.3f t)" % (mass_t, fixed_t))
    fl = _Reentry(body, mass_t, shield, st, v_rot_ms, atm_disp, thrust_disp,
                  wind_disp, live_wind_shear_ms)
    g = math.radians(entry_fpa_deg)
    y = [fl.R + entry_alt_m, 0.0, entry_speed_ms * math.sin(g),
         entry_speed_ms * math.cos(g), mass_t * 1000.0,
         shield["ablator_mass_t"] * 1000.0]
    abl0 = y[5]
    n_eng = st["engine_count"] if st else 0
    t = 0.0
    mem = {}
    res = {"outcome": "timeout", "warnings": [], "error": None,
           "peak_g": 0.0, "peak_heat_wm2": 0.0, "peak_conv_wm2": 0.0,
           "peak_rad_wm2": 0.0, "peak_q_pa": 0.0, "touchdown_speed_ms": None,
           "chute_deploy_alt_m": None, "max_mem_bytes": 0, "history": [],
           "max_ops_step": 0, "entry_speed_ms": entry_speed_ms,
           "entry_fpa_deg": entry_fpa_deg, "entry_alt_m": entry_alt_m}
    cmd = {"aoa_cmd_deg": 0.0, "bank_deg": 0.0, "throttle": 0.0,
           "active_engines": max(1, n_eng)}
    t_chute = None
    entered = False
    n = 0

    def finish(outcome):
        r, th, vr, vt, m, abl = y
        res.update(outcome=outcome, t=t, downrange_m=th * fl.R,
                   alt_m=r - fl.R, final_mass_t=m / 1000.0,
                   ablator_remaining_t=max(0.0, abl) / 1000.0,
                   ablator_used_t=(abl0 - max(0.0, abl)) / 1000.0,
                   ablator_margin=(max(0.0, abl) / abl0 if abl0 > 0 else 0.0),
                   propellant_used_t=(st["propellant_mass_t"] - fl.fuel_t
                                      if st else 0.0),
                   v_surface_ms=math.hypot(vr, vt - fl.v_rot * r / fl.R))
        apo, peri, e = apsides(r, vr, vt, fl.mu, fl.R)
        res.update(apoapsis_m=apo, periapsis_m=peri, ecc=e)
        return res

    while t < max_time_s:
        # parachute deployment (automatic; assumption, see module doc)
        alt = y[0] - fl.R
        if fl.chute_cda > 0.0:
            if t_chute is None:
                ae = fl.aero(y[0], y[2], y[3])
                if alt < CHUTE_DEPLOY_ALT_M and ae["mach"] < CHUTE_DEPLOY_MACH:
                    t_chute = t
                    res["chute_deploy_alt_m"] = alt
            if t_chute is not None:
                fl.chute_frac = min(1.0, (t - t_chute + DT) / CHUTE_INFLATE_S)

        info, _ = fl.envelope(y, cmd)
        telem = fl.telem(t, y, info, cmd)
        ops = [0]
        if count_ops:
            def tracer(frame, event, arg):
                if event == "line":
                    ops[0] += 1
                return tracer
            sys.settrace(tracer)
        try:
            raw = step(telem, mem)
        except Exception as exc:  # noqa: BLE001  (VM runtime error)
            res["error"] = "%s: %s" % (type(exc).__name__, exc)
            return finish("script_error")
        finally:
            if count_ops:
                sys.settrace(None)
        res["max_ops_step"] = max(res["max_ops_step"], ops[0])
        if n % 20 == 0:
            res["max_mem_bytes"] = max(res["max_mem_bytes"], len(repr(mem)))
        new, err, warn = _validate_cmd(raw, n_eng)
        if err:
            res["error"] = err
            return finish("script_error")
        if warn and len(res["warnings"]) < 20:
            res["warnings"].append("t=%.1f: %s" % (t, warn))
        cmd = new

        info, rud = fl.envelope(y, cmd)
        res["peak_g"] = max(res["peak_g"], info["g_load"])
        res["peak_heat_wm2"] = max(res["peak_heat_wm2"], info["q_dot"])
        res["peak_conv_wm2"] = max(res["peak_conv_wm2"], info["q_conv"])
        res["peak_rad_wm2"] = max(res["peak_rad_wm2"], info["q_rad"])
        res["peak_q_pa"] = max(res["peak_q_pa"], info["q"])
        if rud:
            return finish(rud)
        if (stop_below_speed_ms and entered
                and info["v_air"] < stop_below_speed_ms):
            return finish("stopped")

        _, mdot, _, _ = fl.engine(info["p"], cmd["throttle"],
                                  cmd["active_engines"])
        burn = 1.0
        if mdot > 0 and mdot * DT / 1000.0 > fl.fuel_t:
            burn = fl.fuel_t / (mdot * DT / 1000.0)

        y0 = list(y)
        k1 = fl.deriv(y0, cmd, burn)
        k2 = fl.deriv([a + 0.5 * DT * b for a, b in zip(y0, k1)], cmd, burn)
        k3 = fl.deriv([a + 0.5 * DT * b for a, b in zip(y0, k2)], cmd, burn)
        k4 = fl.deriv([a + DT * b for a, b in zip(y0, k3)], cmd, burn)
        y = [a + DT / 6.0 * (b + 2 * c + 2 * d + e)
             for a, b, c, d, e in zip(y0, k1, k2, k3, k4)]
        if y[5] < 0.0:              # cannot ablate more than is left
            y[4] -= y[5]
            y[5] = 0.0
        burned_t = ((y0[4] - y[4]) - (y0[5] - y[5])) / 1000.0
        fl.fuel_t = max(0.0, fl.fuel_t - max(0.0, burned_t))
        if fl.fuel_t < 1e-9:
            fl.fuel_t = 0.0
        t += DT
        n += 1
        alt = y[0] - fl.R
        if alt < fl.atm_top:
            entered = True
        if record_every and n % record_every == 0:
            res["history"].append(dict(telem, aoa_cmd_deg=cmd["aoa_cmd_deg"],
                                       bank_deg=cmd["bank_deg"],
                                       throttle=cmd["throttle"]))
        if alt <= 0.0:
            # touchdown: interpolate the surface speed back to alt = 0
            frac = (y0[0] - fl.R) / max(1e-9, (y0[0] - y[0]))
            frac = min(1.0, max(0.0, frac))
            vr = y0[2] + frac * (y[2] - y0[2])
            vt = y0[3] + frac * (y[3] - y0[3])
            v_td = math.hypot(vr, vt - fl.v_rot)
            res["touchdown_speed_ms"] = v_td
            return finish("landed" if v_td <= MAX_TOUCHDOWN_MS
                          else "hard_landing")
        if alt > entry_alt_m + SKIP_MARGIN_M and y[2] > 0.0:
            return finish("skip_out")
        info, rud = fl.envelope(y, cmd)
        if rud:
            res["peak_g"] = max(res["peak_g"], info["g_load"])
            return finish(rud)
    return finish("timeout")


def sweep_reentry(step, mass_t, heatshield, cases, **kw):
    """Fly every case (dicts of fly_reentry kwargs, e.g. dispersion_cases(n)
    or entry fpa/speed variations). Returns (landed_count, results)."""
    if isinstance(step, str):
        step = load_vm_script(step)
    out = []
    for c in cases:
        args = dict(kw)
        args.update(c)
        out.append(fly_reentry(step, mass_t, heatshield, **args))
    return sum(1 for r in out if r["outcome"] == "landed"), out


# ---------------------------------------------------------------- corridor

def _const_step(aoa, bank):
    def step(telem, mem):
        return {"aoa_cmd_deg": aoa, "bank_deg": bank}
    return step


STEEP_FAIL = ("rud_g_load", "rud_burn_through")


def entry_corridor(mass_t, heatshield, body="earth", entry_speed_ms=None,
                   step=None, fpa_min=-30.0, fpa_max=-0.1, grid=0.5,
                   tol=0.02, **kw):
    """Entry corridor for a vehicle at entry_speed_ms.

    With step=None the classic bounds are used: the steep (undershoot)
    limit flies full lift-up (aoa 30, bank 0), the shallow (overshoot)
    limit full lift-down (aoa 30, bank 180). With a step function both
    bounds fly that guidance.

    Returns {"steep_fpa_deg": steepest fpa without a g-load / burn-through
    RUD, "shallow_fpa_deg": shallowest fpa that does not skip out,
    "table": [(fpa, outcome_steep_mode, outcome_shallow_mode), ...]}.
    Either bound is None if no grid point passes. Flights stop once
    v_air < 600 m/s (the g and heat peaks are over by then).
    """
    if isinstance(step, str):
        step = load_vm_script(step)
    up = step or _const_step(30.0, 0.0)
    down = step or _const_step(30.0, 180.0)
    kw.setdefault("stop_below_speed_ms", 600.0)

    def fly(fn, fpa):
        return fly_reentry(fn, mass_t, heatshield, body=body,
                           entry_speed_ms=entry_speed_ms, entry_fpa_deg=fpa,
                           **kw)["outcome"]

    fpas = []
    f = fpa_max
    while f >= fpa_min - 1e-9:
        fpas.append(round(f, 6))
        f -= grid
    table = [(f, fly(up, f), fly(down, f)) for f in fpas]

    def refine(fn, good, bad, failed):
        while abs(good - bad) > tol:
            mid = 0.5 * (good + bad)
            if failed(fly(fn, mid)):
                bad = mid
            else:
                good = mid
        return good

    steep = shallow = None
    ok_steep = [f for f, o, _ in table if o not in STEEP_FAIL]
    if ok_steep:
        g = min(ok_steep)
        worse = [f for f, o, _ in table if f < g and o in STEEP_FAIL]
        steep = refine(up, g, max(worse), lambda o: o in STEEP_FAIL) \
            if worse else g
    ok_shallow = [f for f, _, o in table if o != "skip_out"]
    if ok_shallow:
        g = max(ok_shallow)
        worse = [f for f, _, o in table if f > g and o == "skip_out"]
        shallow = refine(down, g, min(worse), lambda o: o == "skip_out") \
            if worse else g
    return {"steep_fpa_deg": steep, "shallow_fpa_deg": shallow,
            "table": table}
