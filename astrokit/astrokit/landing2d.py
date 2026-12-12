"""Local twin of the Space Race 0.5 s polar 2D RK4 engine for the
`booster_landing` and `powered_descent` phases (/docs/physics 4.1-4.3,
/docs/flight-vm).

Same equations of motion as astrokit.flight2d (state (r, theta, v_r, v_t),
rotating-frame theta term, v_rot), same barometric atmosphere, nozzle
backpressure and 0.32 throttle floor (rocket.py), but:

  * pitch_deg is -180..180 (+90 radial up, 0 horizontal prograde, +/-180
    horizontal retrograde, -90 radial down); omitted -> +90, NOT retrograde.
  * Booster recovery drag: constant Cd 1.15, A_ref = clamp(6.5 + 0.045 *
    m_prop_s1_t, 7, 28) m^2, heating q_dot = k_SG * sqrt(rho / 2) * v_air^3,
    zero synoptic wind.
  * Booster envelope: Q <= 72 kPa, load <= 14.5 g; touchdown (alt <= 0)
    v_surface <= 3.5 m/s inside the RTLS / ASDS zone.
  * Powered descent: touchdown v_surface <= 7.5 m/s (g0 >= 0.05) or
    clamp(0.45 * v_esc, 1.2, 4.5) m/s on microgravity bodies, where
    anchor_grapple must be on below 40 m; effective terrain slope <= 28 deg,
    reducible with divert_cmd_ms (0..12) below 800 m.

The flight script's `step(telem, mem)` is the file you upload; load it with
flight2d.load_vm_script (done for you when you pass a path or source).

Where the docs are silent, this module makes these choices (verify with one
HITL run before trusting margins):
  * m_prop_s1_t in the booster A_ref is the stage's propellant *capacity*
    (StageSpec propellant_mass_t), not the propellant left.
  * Booster heating is reported (peak_heat_wm2) but has no RUD limit; there
    is no Q*sin(aoa) limit in landing phases (none is listed).
  * Load = |thrust + drag| / (m g0), as in flight2d. Envelope checked at the
    start of every step with the new command, and on the final state.
  * Touchdown speed: v_surface_ms is linearly interpolated to the alt = 0
    crossing; the verdict uses max(interpolated, end-of-step) speed.
  * "Zero synoptic wind" = no wind at all unless you pass
    live_wind_shear_ms (then flight2d's live-shear profile is used).
  * Standalone booster_landing fuel: the stand presumably loads
    propellant_mass_t * fuel_fraction; you pass fuel_t explicitly here.
  * RTLS: pad at downrange 0, pad_error_m = |downrange_m|. ASDS: droneship
    at `droneship_downrange_m`, pad_error_m = |downrange_m - droneship|;
    success needs downrange_m in [20, 680] km (the docs' rule) and, unless
    asds_radius_m is None, pad_error_m <= asds_radius_m (1500 m, assumed
    deck-sized like the RTLS radius). The server may accept any touchdown
    in the ASDS band; this twin is stricter by default.
  * Powered-descent drag (Mars, any body with air): the booster model
    (Cd 1.15, A_ref from the lander's propellant capacity) unless
    drag_area_m2 is given. No Q / g limits in powered descent (none listed).
  * Divert: divert_cmd_ms is an out-of-plane lateral speed. Below 800 m the
    lander translates sideways at that speed; the effective slope is
        slope_eff = max(0, terrain_slope_deg - 0.05 deg/m * lateral_travel_m)
    (1 deg flatter per 20 m of divert travel). Every change of the command
    costs |delta divert| m/s of delta-v at the main engine's Isp_eff, and
    the lateral speed adds to the touchdown speed (hypot), so zero it before
    touchdown. Above 800 m divert commands are ignored (no cost).
    telem terrain_slope_deg reports the current *effective* slope.
  * anchor_grapple latches on the step it is commanded True (any altitude);
    a microgravity touchdown without it latched is "no_anchor".
    anchor_required_above_ms is 0.0 on microgravity bodies (always required)
    and 1e9 elsewhere; boulder_hazard is 0.0 (not modelled).
  * Microgravity bodies are not in the planetary table; MICRO_BODIES gives
    Phobos / Deimos with the docs' g0 and assumed radii (11.1 / 6.2 km).
    belt_psyche (g0 = 0.124) is *not* microgravity by the docs' 0.05 rule.
  * Default descent start states (the docs give none): see
    default_descent_state().
"""
import math
import sys

from .constants import BODIES, G0
from .rocket import validate_stage, backpressure_eta, THROTTLE_FLOOR
from . import flight2d as f2

DT = f2.DT
BOOSTER_CD = 1.15
BOOSTER_MAX_Q = 72000.0
BOOSTER_MAX_G = 14.5
BOOSTER_TOUCHDOWN_MS = 3.5
RTLS_RADIUS_M = 1500.0
ASDS_ZONE_M = (20000.0, 680000.0)
DESCENT_TOUCHDOWN_MS = 7.5
MICROGRAVITY_G0 = 0.05
ANCHOR_ALT_M = 40.0
MAX_SLOPE_DEG = 28.0
DIVERT_MAX_MS = 12.0
DIVERT_ALT_M = 800.0
DIVERT_SLOPE_PER_M = 0.05      # assumption: deg of slope removed per m

# Flight stand: "standalone booster_landing starts Stage 1 at 62 km alt,
# 95 km downrange, v_r = +380 m/s, v_t = v_rot + 1550 m/s".
STANDALONE_BOOSTER_START = {"alt_m": 62000.0, "downrange_m": 95000.0,
                            "v_radial_ms": 380.0, "v_t_over_rot_ms": 1550.0}

# Airless microgravity bodies (g0 from the docs; radius / rotation assumed).
MICRO_BODIES = {
    "phobos": dict(g0=0.0057, radius_km=11.1, rot_vel_ms=2.5, rho0=0.0,
                   atm_top_km=0.0, k_sg=0.0, parking_alt_km=10.0),
    "deimos": dict(g0=0.0030, radius_km=6.2, rot_vel_ms=1.3, rho0=0.0,
                   atm_top_km=0.0, k_sg=0.0, parking_alt_km=6.0),
}

FORBIDDEN_TELEM = f2.FORBIDDEN_TELEM


# ---------------------------------------------------------------- formulas

def booster_area_m2(m_prop_s1_t):
    """Booster recovery A_ref = clamp(6.5 + 0.045 * m_prop_s1_t, 7, 28) m^2."""
    return min(28.0, max(7.0, 6.5 + 0.045 * m_prop_s1_t))


def booster_heat_wm2(rho, v_air, k_sg):
    """Booster recovery heating q_dot = k_SG * sqrt(rho / 2) * v_air^3."""
    if rho <= 0.0:
        return 0.0
    return k_sg * math.sqrt(rho / 2.0) * v_air ** 3


def descent_touchdown_limit_ms(g0, v_esc_ms):
    """Safe powered-descent touchdown speed: 7.5 m/s if g0 >= 0.05 m/s^2,
    else clamp(0.45 * v_esc, 1.2, 4.5) m/s."""
    if g0 >= MICROGRAVITY_G0:
        return DESCENT_TOUCHDOWN_MS
    return min(4.5, max(1.2, 0.45 * v_esc_ms))


def effective_slope_deg(slope_deg, lateral_travel_m):
    """Assumed divert model: 1 deg flatter per 20 m of divert travel."""
    return max(0.0, slope_deg - DIVERT_SLOPE_PER_M * lateral_travel_m)


def body_params(body):
    """Planet dict (constants.BODIES / MICRO_BODIES name, or your own dict
    with at least g0 and radius_km). Fills mu (m^3/s^2) and the name."""
    if isinstance(body, dict):
        b = dict(body)
        name = b.get("name", "custom")
    elif body in BODIES:
        b, name = dict(BODIES[body]), body
    elif body in MICRO_BODIES:
        b, name = dict(MICRO_BODIES[body]), body
    else:
        raise ValueError("unknown body %r" % (body,))
    for k in ("g0", "radius_km"):
        if k not in b:
            raise ValueError("body needs %s" % k)
    b.setdefault("rho0", 0.0)
    b.setdefault("atm_top_km", 0.0)
    b.setdefault("k_sg", 0.0)
    b.setdefault("rot_vel_ms", 0.0)
    b.setdefault("parking_alt_km", 0.0)
    if b["rho0"] > 0.0 and name not in BODIES:
        raise ValueError("atmospheric custom bodies are not supported")
    if not b.get("mu"):
        b["mu"] = b["g0"] / 1000.0 * b["radius_km"] ** 2     # km^3/s^2
    b["name"] = name
    b["mu_m3"] = b["mu"] * 1e9
    b["R_m"] = b["radius_km"] * 1000.0
    return b


def v_rot_ms(b, lat_deg, az_deg):
    """Surface rotation speed along the flight azimuth (flight2d convention:
    Earth 465.1 cos(lat) sin(az), other bodies rot_vel sin(az))."""
    if b["name"] == "earth":
        return (b["rot_vel_ms"] * math.cos(math.radians(lat_deg))
                * math.sin(math.radians(az_deg)))
    return b["rot_vel_ms"] * math.sin(math.radians(az_deg))


def default_descent_state(body="moon"):
    """Start state for fly_powered_descent when you give none (the docs give
    no stand default; these are this module's assumptions):

      * airless, g0 >= 0.05: periapsis of a Hohmann deorbit ellipse from the
        parking orbit down to 15 km (or 0.6 x parking altitude if lower):
        v_r = 0, v_tangential (inertial) = vis-viva speed there.
        Moon: 15 km, 1692.7 m/s inertial.
      * atmospheric (Mars, Venus, Earth): after entry, before retro-
        propulsion: 12 km, v_r = -80 m/s, 450 m/s surface-relative horizontal.
      * microgravity: 2 km, v_r = -2 m/s, 1 m/s surface-relative horizontal.
    Returns {alt_m, downrange_m, v_radial_ms, and v_tangential_ms (inertial)
    or v_t_over_rot_ms (surface-relative)}."""
    b = body_params(body)
    if b["rho0"] > 0.0:
        return {"alt_m": 12000.0, "downrange_m": 0.0, "v_radial_ms": -80.0,
                "v_t_over_rot_ms": 450.0}
    if b["g0"] < MICROGRAVITY_G0:
        return {"alt_m": 2000.0, "downrange_m": 0.0, "v_radial_ms": -2.0,
                "v_t_over_rot_ms": 1.0}
    R, mu = b["R_m"], b["mu_m3"]
    park = b["parking_alt_km"] * 1000.0 or 100000.0
    peri = min(15000.0, 0.6 * park)
    ra, rp = R + park, R + peri
    a = 0.5 * (ra + rp)
    return {"alt_m": peri, "downrange_m": 0.0, "v_radial_ms": 0.0,
            "v_tangential_ms": math.sqrt(mu * (2.0 / rp - 1.0 / a))}


def state_from_telem(telem):
    """Initial state for fly_booster_landing from a flight2d telem/history
    record (e.g. the stage_sep step of an ascent run with record_every=1)."""
    return {"alt_m": telem["alt_m"], "downrange_m": telem["downrange_m"],
            "v_radial_ms": telem["v_radial_ms"],
            "v_tangential_ms": telem["v_tangential_ms"]}


# ---------------------------------------------------------------- vehicle

class _Craft:
    """One stage (+ payload) flying in the polar 2D frame."""

    def __init__(self, phase, stage, fuel_t, payload_t, b, lat_deg, az_deg,
                 cd, a_ref, atm_disp, thrust_disp, wind_disp, live_shear,
                 elevation_m):
        self.phase = phase
        self.s = stage
        self.fuel = float(fuel_t)
        self.payload = float(payload_t)
        self.b = b
        self.body = b["name"]
        self.R, self.mu = b["R_m"], b["mu_m3"]
        self.v_rot = v_rot_ms(b, lat_deg, az_deg)
        self.cd, self.a_ref = cd, a_ref
        self.atm_disp, self.thrust_disp = atm_disp, thrust_disp
        self.wind_disp, self.live_shear = wind_disp, live_shear
        self.elev = elevation_m
        self.atm_top = b["atm_top_km"] * 1000.0

    def mass_kg(self):
        return (self.s["dry_mass_t"] + self.fuel + self.payload) * 1000.0

    def engine(self, p_amb, throttle, active):
        s = self.s
        eta = backpressure_eta(p_amb, s["nozzle_expansion_ratio"])
        f_max = (s["engine_count"] * s["thrust_per_engine_kn"] * 1000.0
                 * eta * self.thrust_disp)
        isp = s["isp_vac_s"] * eta
        if throttle <= 0.0 or self.fuel <= 0.0:
            return 0.0, 0.0, isp, f_max
        f = f_max * min(1.0, max(THROTTLE_FLOOR, throttle)) \
            * (active / float(s["engine_count"]))
        return f, f / (isp * G0), isp, f_max

    def aero(self, r, vr, vt):
        alt = r - self.R
        if self.b["rho0"] > 0.0:
            rho, p, a_snd, h = f2.atmosphere(alt, self.body, self.elev,
                                             self.atm_disp)
        else:
            rho, p, a_snd, h = 0.0, 0.0, 300.0, max(0.0, alt)
        w = 0.0
        if self.live_shear and h < self.atm_top:
            w = f2.wind_ms(h, self.body, self.live_shear, self.wind_disp)
        v_air_t = vt - self.v_rot * (r / self.R) - w
        v_air = math.hypot(vr, v_air_t)
        return {"rho": rho, "p": p, "a": a_snd, "h": h, "wind": w,
                "v_air_t": v_air_t, "v_air": v_air, "mach": v_air / a_snd,
                "q": 0.5 * rho * v_air * v_air}

    def deriv(self, y, cmd, burn_frac):
        r, th, vr, vt, m = y
        ae = self.aero(r, vr, vt)
        drag = ae["q"] * self.cd * self.a_ref
        if ae["v_air"] > 1e-6:
            d_r = -drag * vr / ae["v_air"]
            d_t = -drag * ae["v_air_t"] / ae["v_air"]
        else:
            d_r = d_t = 0.0
        f, mdot, _, _ = self.engine(ae["p"], cmd["throttle"],
                                    cmd["active_engines"])
        f *= burn_frac
        mdot *= burn_frac
        pr = math.radians(cmd["pitch_deg"])
        return [vr,
                vt / r - self.v_rot / self.R,
                (f * math.sin(pr) + d_r) / m - self.mu / (r * r) + vt * vt / r,
                (f * math.cos(pr) + d_t) / m - vr * vt / r,
                -mdot]

    def info(self, y, cmd):
        r, th, vr, vt, m = y
        ae = self.aero(r, vr, vt)
        drag = ae["q"] * self.cd * self.a_ref
        f, mdot, isp, f_max = self.engine(ae["p"], cmd["throttle"],
                                          cmd["active_engines"])
        pr = math.radians(cmd["pitch_deg"])
        dx = drag * ae["v_air_t"] / ae["v_air"] if ae["v_air"] > 1e-6 else 0.0
        dy = drag * vr / ae["v_air"] if ae["v_air"] > 1e-6 else 0.0
        g_load = math.hypot(f * math.cos(pr) - dx, f * math.sin(pr) - dy) \
            / m / G0
        fpa = math.atan2(vr, ae["v_air_t"]) if ae["v_air"] > 15.0 \
            else math.pi / 2.0
        aoa = min(math.pi, abs(pr - fpa)) if ae["v_air"] > 40.0 else 0.0
        heat = booster_heat_wm2(ae["rho"], ae["v_air"], self.b["k_sg"])
        return dict(ae, drag=drag, thrust=f, mdot=mdot, isp=isp, f_max=f_max,
                    g_load=g_load, aoa=aoa, heat=heat)

    def telem(self, t, y, inf, extra):
        r, th, vr, vt, m = y
        s = self.s
        R, mu = self.R, self.mu
        v_rel_t = vt - self.v_rot * (r / R)
        v_surf = math.hypot(vr, v_rel_t)
        out = {
            "phase": self.phase, "body_id": self.body, "t": t,
            "alt_m": r - R, "r_m": r, "body_radius_m": R,
            "body_mu_m3_s2": mu, "body_g_ms2": self.b["g0"],
            "gravity_ms2": self.b["g0"], "local_g_ms2": mu / (r * r),
            "rot_vel_ms": self.v_rot, "escape_vel_ms": math.sqrt(2 * mu / r),
            "target_alt_m": 0.0, "downrange_m": th * R,
            "v_radial_ms": vr, "v_tangential_ms": vt,
            "v_rel_tangential_ms": v_rel_t, "v_surface_ms": v_surf,
            "v_air_ms": inf["v_air"], "wind_shear_ms": inf["wind"],
            "orbital_speed_ms": math.hypot(vr, vt), "speed_ms": v_surf,
            "mach": inf["mach"], "dyn_pressure_pa": inf["q"],
            "aoa_deg": math.degrees(inf["aoa"]),
            "atm_pressure_pa": inf["p"], "heat_flux_wm2": inf["heat"],
            "convective_heat_wm2": inf["heat"], "radiative_heat_wm2": 0.0,
            "ablator_remaining_t": 0.0, "g_load": inf["g_load"],
            "mass_t": m / 1000.0, "stage_idx": 0, "stage_fuel_t": self.fuel,
            "engine_count": s["engine_count"],
            "single_engine_thrust_kn": inf["f_max"] / 1000.0
            / s["engine_count"],
            "min_throttle": THROTTLE_FLOOR,
            "max_thrust_kn": inf["f_max"] / 1000.0,
            "isp_eff_s": inf["isp"],
            "nozzle_eps": s["nozzle_expansion_ratio"],
            "fairing_attached": False, "chutes_deployed": False,
            "chute_max_mass_t": 0.0, "boulder_hazard": 0.0,
        }
        out.update(extra)
        return out

    def rk4(self, y0, cmd, burn):
        k1 = self.deriv(y0, cmd, burn)
        k2 = self.deriv([a + 0.5 * DT * b for a, b in zip(y0, k1)], cmd, burn)
        k3 = self.deriv([a + 0.5 * DT * b for a, b in zip(y0, k2)], cmd, burn)
        k4 = self.deriv([a + DT * b for a, b in zip(y0, k3)], cmd, burn)
        return [a + DT / 6.0 * (b + 2 * c + 2 * d + e)
                for a, b, c, d, e in zip(y0, k1, k2, k3, k4)]

    def burn_fraction(self, p_amb, cmd):
        _, mdot, _, _ = self.engine(p_amb, cmd["throttle"],
                                    cmd["active_engines"])
        if mdot > 0:
            need_t = mdot * DT / 1000.0
            if need_t > self.fuel:
                return self.fuel / need_t
        return 1.0


def _initial_y(craft, state):
    R = craft.R
    r = R + float(state["alt_m"])
    th = float(state.get("downrange_m", 0.0)) / R
    vr = float(state.get("v_radial_ms", 0.0))
    if state.get("v_tangential_ms") is not None:
        vt = float(state["v_tangential_ms"])
    else:
        vt = craft.v_rot + float(state.get("v_t_over_rot_ms", 0.0))
    return [r, th, vr, vt, craft.mass_kg()]


def _validate_landing_cmd(cmd, n_engines, descent):
    """Normalise a booster_landing / powered_descent step() return value.
    Returns (cmd, error or None, warning or None)."""
    if not isinstance(cmd, dict):
        return None, "step() must return a dict, got %r" % (cmd,), None
    warn = None
    thr = cmd.get("throttle", 0.0)
    pitch = cmd.get("pitch_deg", 90.0)
    act = cmd.get("active_engines", n_engines)
    div = cmd.get("divert_cmd_ms", 0.0) if descent else 0.0
    try:
        thr, pitch, div = float(thr), float(pitch), float(div)
    except (TypeError, ValueError):
        return None, "throttle/pitch_deg/divert_cmd_ms must be numbers", None
    if thr != thr or pitch != pitch or div != div:
        return None, "throttle/pitch_deg/divert_cmd_ms is NaN", None
    if not 0.0 <= thr <= 1.0:
        return None, "throttle %r outside 0.0 | 0.32..1.0" % thr, None
    if 0.0 < thr < THROTTLE_FLOOR:
        warn = "throttle %.3f below the 0.32 floor (clamped up)" % thr
    if not -180.0 <= pitch <= 180.0:
        return None, "pitch_deg %r outside -180..180" % pitch, None
    if not (isinstance(act, int) and not isinstance(act, bool)
            and 1 <= act <= n_engines):
        return None, "active_engines %r outside 1..%d" % (act, n_engines), None
    if not 0.0 <= div <= DIVERT_MAX_MS:
        return None, "divert_cmd_ms %r outside 0..12" % div, None
    return {"throttle": thr, "pitch_deg": pitch, "active_engines": act,
            "divert_cmd_ms": div,
            "anchor_grapple": bool(cmd.get("anchor_grapple", False))}, \
        None, warn


def _run(craft, step, y, res, verdict, extra_fn, max_time_s, record_every,
         count_ops, envelope, on_cmd=None):
    """Shared step loop. verdict(y_end, v_touch) -> outcome at touchdown;
    extra_fn(y) -> phase-specific telem keys; envelope(info) -> rud or None;
    on_cmd(cmd, y) applies phase-specific discrete effects."""
    if isinstance(step, str):
        step = f2.load_vm_script(step)
    t = 0.0
    mem = {}
    m_start = y[4]
    n_eng = craft.s["engine_count"]
    descent = craft.phase == "powered_descent"
    cmd = {"throttle": 0.0, "pitch_deg": 90.0, "active_engines": n_eng,
           "divert_cmd_ms": 0.0, "anchor_grapple": False}
    n = 0

    def finish(outcome, yy):
        res.update(outcome=outcome, t=t, fuel_left_t=craft.fuel,
                   propellant_used_t=(m_start - yy[4]) / 1000.0,
                   downrange_m=yy[1] * craft.R, alt_m=yy[0] - craft.R)
        return res

    while t < max_time_s:
        inf = craft.info(y, cmd)
        telem = craft.telem(t, y, inf, extra_fn(y))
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
            return finish("script_error", y)
        finally:
            if count_ops:
                sys.settrace(None)
        res["max_ops_step"] = max(res["max_ops_step"], ops[0])
        if n % 20 == 0:
            res["max_mem_bytes"] = max(res["max_mem_bytes"], len(repr(mem)))
        new, err, warn = _validate_landing_cmd(raw, n_eng, descent)
        if err:
            res["error"] = err
            return finish("script_error", y)
        if warn and len(res["warnings"]) < 20:
            res["warnings"].append("t=%.1f: %s" % (t, warn))
        cmd = new
        if on_cmd:
            on_cmd(cmd, y)
            y[4] = craft.mass_kg()

        inf = craft.info(y, cmd)
        res["peak_q_pa"] = max(res["peak_q_pa"], inf["q"])
        res["peak_g"] = max(res["peak_g"], inf["g_load"])
        res["peak_heat_wm2"] = max(res["peak_heat_wm2"], inf["heat"])
        rud = envelope(inf, cmd)
        if rud:
            return finish(rud, y)

        burn = craft.burn_fraction(inf["p"], cmd)
        y0 = list(y)
        y = craft.rk4(y0, cmd, burn)
        burned_t = (y0[4] - y[4]) / 1000.0
        if burned_t > 0.0:
            res["delta_v_expended_ms"] += inf["isp"] * G0 * math.log(
                y0[4] / y[4])
        craft.fuel = max(0.0, craft.fuel - burned_t)
        if craft.fuel < 1e-9:
            craft.fuel = 0.0
        y[4] = craft.mass_kg()
        t += DT
        n += 1
        if record_every and n % record_every == 0:
            res["history"].append(dict(telem, throttle=cmd["throttle"],
                                       pitch_deg=cmd["pitch_deg"],
                                       active_engines=cmd["active_engines"],
                                       divert_cmd_ms=cmd["divert_cmd_ms"]))
        if y[0] <= craft.R:
            a0, a1 = y0[0] - craft.R, y[0] - craft.R
            fr = a0 / (a0 - a1) if a0 > a1 else 1.0
            vs = []
            for yy in (y0, y):
                vs.append((yy[2], yy[3] - craft.v_rot * yy[0] / craft.R))
            vr_i = vs[0][0] + fr * (vs[1][0] - vs[0][0])
            vt_i = vs[0][1] + fr * (vs[1][1] - vs[0][1])
            v_int = math.hypot(vr_i, vt_i)
            v_end = math.hypot(vs[1][0], vs[1][1])
            res["touchdown_interp_ms"] = v_int
            res["touchdown_end_ms"] = v_end
            th_i = y0[1] + fr * (y[1] - y0[1])
            res["touchdown_downrange_m"] = th_i * craft.R
            return finish(verdict(y, th_i, max(v_int, v_end)), y)

    inf = craft.info(y, cmd)
    rud = envelope(inf, cmd)
    return finish(rud or "timeout", y)


def _new_result():
    return {"outcome": "timeout", "warnings": [], "error": None,
            "peak_q_pa": 0.0, "peak_g": 0.0, "peak_heat_wm2": 0.0,
            "delta_v_expended_ms": 0.0, "max_mem_bytes": 0, "history": [],
            "max_ops_step": 0, "touchdown_speed_ms": None,
            "pad_error_m": None}


# ---------------------------------------------------------------- booster

def fly_booster_landing(step, stage_spec, fuel_t, state=None, lat_deg=28.57,
                        az_deg=45.0, body="earth", pad="asds",
                        droneship_downrange_m=300000.0,
                        asds_radius_m=RTLS_RADIUS_M, elevation_m=0.0,
                        atm_disp=1.0, thrust_disp=1.0, wind_disp=0.0,
                        live_wind_shear_ms=0.0, max_time_s=900.0,
                        record_every=None, count_ops=False):
    """Fly a booster_landing `step` (function, path or source) on Stage 1.

    stage_spec   Stage 1 StageSpec dict (validated here; must be reusable)
    fuel_t       propellant on board at the start (> 0.1 t, <= capacity)
    state        {alt_m, downrange_m, v_radial_ms, v_tangential_ms |
                 v_t_over_rot_ms}; default STANDALONE_BOOSTER_START
    pad          "rtls" (pad at downrange 0) or "asds" (droneship at
                 droneship_downrange_m, which must be in [20, 680] km)

    Returns {outcome: "landed" | "rud_max_q" | "rud_g_load" |
    "rud_engine_atmospheric_block" | "hard_landing" | "missed_zone" |
    "fuel_exhausted_crash" | "script_error" | "timeout", touchdown_speed_ms,
    touchdown_downrange_m, pad_error_m, peak_q_pa, peak_g, peak_heat_wm2,
    propellant_used_t, fuel_left_t, delta_v_expended_ms, t, warnings, error,
    history (record_every), max_ops_step (count_ops), max_mem_bytes}."""
    s = validate_stage(stage_spec, 0)
    if not s["reusable"]:
        raise ValueError("booster_landing needs Stage 1 reusable: true")
    fuel_t = float(fuel_t)
    if not 0.1 < fuel_t <= s["propellant_mass_t"] + 1e-9:
        raise ValueError("fuel_t must be in (0.1, %g] t (the server only "
                         "flies recovery with > 0.1 t left), got %r"
                         % (s["propellant_mass_t"], fuel_t))
    if pad not in ("rtls", "asds"):
        raise ValueError("pad must be 'rtls' or 'asds', got %r" % (pad,))
    target = 0.0
    if pad == "asds":
        target = float(droneship_downrange_m)
        if not ASDS_ZONE_M[0] <= target <= ASDS_ZONE_M[1]:
            raise ValueError("droneship_downrange_m must be in [20000, "
                             "680000], got %r" % target)
    b = body_params(body)
    craft = _Craft("booster_landing", s, fuel_t, 0.0, b, lat_deg, az_deg,
                   BOOSTER_CD, booster_area_m2(s["propellant_mass_t"]),
                   atm_disp, thrust_disp, wind_disp, live_wind_shear_ms,
                   elevation_m)
    y = _initial_y(craft, state or STANDALONE_BOOSTER_START)
    res = _new_result()
    res.update(pad=pad, target_downrange_m=target,
               a_ref_m2=craft.a_ref)

    def extra(yy):
        dr = yy[1] * craft.R
        return {"pad_error_m": abs(dr - target),
                "max_q_limit_pa": BOOSTER_MAX_Q,
                "max_touchdown_speed_ms": BOOSTER_TOUCHDOWN_MS,
                "terrain_slope_deg": 0.0, "anchor_required_above_ms": 1e9,
                "anchor_grapple_armed": False}

    def envelope(inf, cmd):
        if inf["q"] > BOOSTER_MAX_Q:
            return "rud_max_q"
        if inf["g_load"] > BOOSTER_MAX_G:
            return "rud_g_load"
        if inf["thrust"] > 0 and s["vacuum_only"] and inf["p"] > 1000.0:
            return "rud_engine_atmospheric_block"
        return None

    def verdict(yy, th, v):
        dr = th * craft.R
        err = abs(dr - target)
        res["touchdown_speed_ms"] = v
        res["pad_error_m"] = err
        if v > BOOSTER_TOUCHDOWN_MS:
            return "fuel_exhausted_crash" if craft.fuel <= 0.0 \
                else "hard_landing"
        if pad == "rtls":
            ok = err <= RTLS_RADIUS_M
        else:
            ok = ASDS_ZONE_M[0] <= dr <= ASDS_ZONE_M[1] and (
                asds_radius_m is None or err <= asds_radius_m)
        return "landed" if ok else "missed_zone"

    return _run(craft, step, y, res, verdict, extra, max_time_s,
                record_every, count_ops, envelope)


# ---------------------------------------------------------------- descent

def fly_powered_descent(step, stage_spec, fuel_t, body="moon", state=None,
                        payload_t=0.0, terrain_slope_deg=0.0, lat_deg=0.0,
                        az_deg=90.0, stage_index=1, drag_area_m2=None,
                        atm_disp=1.0, thrust_disp=1.0, wind_disp=0.0,
                        live_wind_shear_ms=0.0, target_downrange_m=None,
                        max_time_s=None, record_every=None, count_ops=False):
    """Fly a powered_descent `step` (function, path or source).

    stage_spec   the lander's StageSpec (validated with stage_index limits)
    fuel_t       propellant on board; payload_t rides along as dead mass
    body         BODIES / MICRO_BODIES name or a dict (g0, radius_km, ...)
    state        start state; default default_descent_state(body)
    terrain_slope_deg  site slope (the divert model lowers it below 800 m)

    Returns {outcome: "landed" | "hard_landing" | "slope_tipover" |
    "no_anchor" | "fuel_exhausted_crash" | "rud_engine_atmospheric_block" |
    "script_error" | "timeout", touchdown_speed_ms, touchdown_limit_ms,
    slope_eff_deg, lateral_travel_m, divert_dv_ms, anchor, peak_g,
    propellant_used_t, fuel_left_t, delta_v_expended_ms, t, ...}."""
    s = validate_stage(stage_spec, stage_index)
    fuel_t = float(fuel_t)
    if not 0.0 < fuel_t <= s["propellant_mass_t"] + 1e-9:
        raise ValueError("fuel_t must be in (0, %g] t, got %r"
                         % (s["propellant_mass_t"], fuel_t))
    b = body_params(body)
    area = drag_area_m2 if drag_area_m2 is not None \
        else booster_area_m2(s["propellant_mass_t"])
    craft = _Craft("powered_descent", s, fuel_t, payload_t, b, lat_deg,
                   az_deg, BOOSTER_CD, area, atm_disp, thrust_disp,
                   wind_disp, live_wind_shear_ms, 0.0)
    y = _initial_y(craft, state or default_descent_state(body))
    micro = b["g0"] < MICROGRAVITY_G0
    v_esc_surf = math.sqrt(2.0 * craft.mu / craft.R)
    limit = descent_touchdown_limit_ms(b["g0"], v_esc_surf)
    if max_time_s is None:
        max_time_s = 6000.0 if micro else 2000.0
    lat = {"v": 0.0, "dist": 0.0, "dv": 0.0, "anchor": False}
    res = _new_result()
    res.update(touchdown_limit_ms=limit, microgravity=micro)

    def slope_now():
        return effective_slope_deg(terrain_slope_deg, lat["dist"])

    def extra(yy):
        dr = yy[1] * craft.R
        return {"pad_error_m": abs(dr - target_downrange_m)
                if target_downrange_m is not None else 0.0,
                "max_q_limit_pa": 0.0, "max_touchdown_speed_ms": limit,
                "terrain_slope_deg": slope_now(),
                "anchor_required_above_ms": 0.0 if micro else 1e9,
                "anchor_grapple_armed": lat["anchor"],
                "divert_speed_ms": lat["v"]}

    def on_cmd(cmd, yy):
        if cmd["anchor_grapple"]:
            lat["anchor"] = True
        want = cmd["divert_cmd_ms"] if yy[0] - craft.R < DIVERT_ALT_M else 0.0
        dv = abs(want - lat["v"])
        if dv > 0.0:
            ae = craft.aero(yy[0], yy[2], yy[3])
            isp = craft.engine(ae["p"], 1.0, 1)[2]
            dm_t = (craft.mass_kg() / 1000.0) * (1.0 - math.exp(
                -dv / (isp * G0)))
            if dm_t <= craft.fuel:
                craft.fuel -= dm_t
                lat["v"] = want
                lat["dv"] += dv
        # lateral travel over the coming step (applies below 800 m only)
        if yy[0] - craft.R < DIVERT_ALT_M:
            lat["dist"] += lat["v"] * DT

    def envelope(inf, cmd):
        if inf["thrust"] > 0 and s["vacuum_only"] and inf["p"] > 1000.0:
            return "rud_engine_atmospheric_block"
        return None

    def verdict(yy, th, v):
        v = math.hypot(v, lat["v"])
        res.update(touchdown_speed_ms=v, slope_eff_deg=slope_now(),
                   pad_error_m=abs(th * craft.R - target_downrange_m)
                   if target_downrange_m is not None else 0.0)
        if v > limit:
            return "fuel_exhausted_crash" if craft.fuel <= 0.0 \
                else "hard_landing"
        if micro and not lat["anchor"]:
            return "no_anchor"
        if slope_now() > MAX_SLOPE_DEG:
            return "slope_tipover"
        return "landed"

    out = _run(craft, step, y, res, verdict, extra, max_time_s,
               record_every, count_ops, envelope, on_cmd)
    out.update(lateral_travel_m=lat["dist"], divert_dv_ms=lat["dv"],
               anchor=lat["anchor"], slope_eff_deg=slope_now())
    return out


# ---------------------------------------------------------------- sweeps

def dispersion_cases(n, seed=1):
    """Same sampler as flight2d (atm_disp, thrust_disp, wind_disp; wind only
    matters with live_wind_shear_ms)."""
    return f2.dispersion_cases(n, seed)


def sweep(fly, step, cases, *args, **kw):
    """Fly `fly(step, *args, **case, **kw)` for every case; returns
    (landed_count, results). Cases may also carry a `state` dict."""
    if isinstance(step, str):
        step = f2.load_vm_script(step)
    results = []
    for c in cases:
        a = dict(kw)
        a.update(c)
        results.append(fly(step, *args, **a))
    return sum(1 for r in results if r["outcome"] == "landed"), results
