"""Local twin of the Space Race 0.5 s polar 2D RK4 flight engine (ascent).

Implements /docs/physics section 4 as written: state (r, theta, v_r, v_t)
with the rotating-frame theta term, elevation-shifted barometric atmosphere
with the 6 km top taper, jet-stream wind, Mach-dependent ascent drag, nozzle
backpressure, the 0.32 throttle floor, staging and fairing jettison, the
ascent RUD envelope and the orbit-insertion test. Your flight script's
`step(telem, mem)` is called every 0.5 s with the raw telem keys of
/docs/flight-vm (no apoapsis/periapsis helpers), inside a namespace that
provides the VM builtins (clamp, sqrt, ...), so the same file you upload
runs here unchanged.

SI units inside (m, m/s, kg, N, Pa); vehicle specs and telem use t and kN
like the sim.

Where the docs are silent, this module makes these choices (check them with
one HITL run before trusting margins):
  * Forces are re-evaluated in every RK4 stage (gravity, drag, thrust with
    backpressure); the command (throttle, pitch, engines) is held for the
    0.5 s step.
  * Axial load ("g_load", RUD above 13 g) = magnitude of the non-gravitational
    acceleration (thrust + drag) / g0, i.e. what an accelerometer reads.
  * aoa uses the pitch commanded for the coming step.
  * The envelope (Q, Q*sin(aoa), heating, g) is checked on the state at the
    start of every step with the new command, and once more at the end.
  * On stages after the first, telemetry reports max_thrust_kn and isp_eff_s
    as 0 for the whole burn (fly_ascent(zero_upper_stage_telem=True), the
    default; HITL #5 run 2 froze the S2 pitch on a guard for exactly that).
  * Telemetry of a DRY stage (stage_fuel_t == 0) reports max_thrust_kn,
    single_engine_thrust_kn and isp_eff_s as 0, like the server does on the
    stage-separation step (verified by HITL #5 for max_thrust_kn; isp_eff_s
    is assumed). Scripts must not divide by them.
  * A stage that runs dry mid-step burns its last propellant at a reduced
    average thrust over the step (mass is exact; the thrust profile isn't).
  * Without a fairing spec the vehicle is "unfaired": A_ref = 16 m^2,
    f = 2.8, Cd x 2.75, heating limit active, max_q_limit 52 kPa.
  * Fairing mass when FairingSpec.mass_t is omitted: 0.01 t per m^2 of side
    area (pi * D * L), roughly a Falcon 9 fairing.
  * Commanding SECO (throttle < 0.01) while outside the orbit envelope does
    not end the flight here; it just coasts. The server may treat the first
    SECO as final, so good scripts only cut off once inside the envelope.
"""
import math
import random
import sys

from .constants import BODIES, G0
from .rocket import validate_stage, backpressure_eta, THROTTLE_FLOOR

DT = 0.5
MAX_Q_DEFAULT = 52000.0
MAX_Q_FAIRING_OFF = 14000.0
MAX_G = 13.0
MAX_HEAT_UNFAIRED = 280000.0
P0 = 101325.0
WIND_PROFILE = {"earth": (11500.0, 4200.0, 26.0),
                "venus": (18000.0, 6000.0, 38.0),
                "mars": (9000.0, 4500.0, 14.0)}

# Telem keys /docs/flight-vm says are deliberately absent
FORBIDDEN_TELEM = ("apoapsis_m", "periapsis_m", "target_orb_vel_ms",
                   "max_accel_ms2", "twr_local", "stopping_dist_m",
                   "mars_retro_required")


# ---------------------------------------------------------------- VM loader

def _clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


VM_NAMESPACE = {
    "abs": abs, "fabs": math.fabs, "sqrt": math.sqrt, "sin": math.sin,
    "cos": math.cos, "tan": math.tan, "asin": math.asin, "acos": math.acos,
    "atan": math.atan, "atan2": math.atan2, "hypot": math.hypot,
    "exp": math.exp, "log": math.log, "log10": math.log10, "pow": pow,
    "floor": math.floor, "ceil": math.ceil, "round": round,
    "radians": math.radians, "degrees": math.degrees, "clamp": _clamp,
    "min": min, "max": max, "sum": sum, "len": len, "int": int,
    "float": float, "bool": bool, "isnan": math.isnan, "isinf": math.isinf,
    "range": range, "True": True, "False": False, "None": None,
}


def _vm_import(name, *args, **kw):
    if name != "math":
        raise ImportError("only 'import math' is allowed in the VM")
    return math


def load_vm_script(path_or_source, entry="step"):
    """Compile a flight script with only the VM builtins available and return
    its entry function. Accepts a file path or source text."""
    src = path_or_source
    name = "<vm script>"
    if "\n" not in path_or_source and path_or_source.endswith(".py"):
        name = path_or_source
        with open(path_or_source) as fh:
            src = fh.read()
    builtins = dict(VM_NAMESPACE)
    builtins["__import__"] = _vm_import
    ns = {"__builtins__": builtins, "__name__": "vm_script"}
    exec(compile(src, name, "exec"), ns)
    if entry not in ns or not callable(ns[entry]):
        raise ValueError("script has no def %s(telem, mem)" % entry)
    return ns[entry]


# ---------------------------------------------------------------- atmosphere

def atmosphere(alt_m, body="earth", elevation_m=0.0, atm_disp=1.0):
    """(rho kg/m^3, p_amb Pa, a_sound m/s, h_asl m) per /docs/physics 4.2."""
    b = BODIES[body]
    h = max(0.0, alt_m) + max(0.0, elevation_m)
    top = b["atm_top_km"] * 1000.0
    if b["rho0"] <= 0.0 or top <= 0.0:
        return 0.0, 0.0, 300.0, h
    temp = max(190.0, b["temp0_k"] - 0.0055 * min(h, 12000.0))
    a = max(180.0, math.sqrt(b["gamma_r"] * temp))
    if h >= top:
        return 0.0, 0.0, a, h
    h_eff = (1.04 if h < 12000.0 else 0.90) * b["h_scale_m"]
    tau = min(1.0, max(0.0, (top - h) / 6000.0))
    decay = math.exp(-h / h_eff) * tau * atm_disp
    # p_0: sea-level pressure. The docs give it only implicitly; Earth uses
    # 101,325 Pa (the cookbook twin). Other bodies scale with rho0.
    p0 = P0 * b["rho0"] / BODIES["earth"]["rho0"]
    return b["rho0"] * decay, p0 * decay, a, h


def wind_ms(h_asl, body="earth", live_shear_ms=0.0, wind_disp=0.0):
    """Synoptic wind (tangential, m/s) per /docs/physics 4.2."""
    if body not in WIND_PROFILE:
        return 0.0
    peak, width, amp = WIND_PROFILE[body]
    z = (h_asl - peak) / width
    if live_shear_ms:
        top = BODIES[body]["atm_top_km"] * 1000.0
        sign = -1.0 if wind_disp < -0.15 else 1.0
        fade = min(1.0, max(0.0, (top - h_asl) / 35000.0))
        return (sign * live_shear_ms * (0.32 + 0.68 * math.exp(-0.5 * z * z))
                * fade * (1.0 + 0.10 * wind_disp))
    return wind_disp * amp * math.exp(-0.5 * z * z)


def ascent_cd(mach, fairing, fairing_attached):
    """(Cd, A_ref m^2) for ascent drag."""
    if fairing:
        d = fairing["diameter_m"]
        f = min(12.0, max(1.5, fairing["length_m"] / d))
        a_ref = math.pi * (max(1.0, d) / 2.0) ** 2
    else:
        f = 2.8
        a_ref = 16.0
    base = min(0.34, max(0.14, 0.34 / math.sqrt(f)))
    trans = 0.28 * math.exp(-((mach - 1.05) / 0.32) ** 2)
    sup = 0.13 / math.sqrt(max(0.3, mach * mach - 0.85)) if mach > 1.25 else 0.0
    return (base + trans + sup) * (1.0 if fairing_attached else 2.75), a_ref


def apsides(r, vr, vt, mu, r_body):
    """(apoapsis_alt_m, periapsis_alt_m, e) by the physics-page vis-viva.
    Apoapsis is inf for E >= 0."""
    energy = 0.5 * (vr * vr + vt * vt) - mu / r
    h = r * vt
    e = math.sqrt(max(0.0, 1.0 + 2.0 * energy * h * h / (mu * mu)))
    if energy >= 0.0:
        return math.inf, h * h / mu / (1.0 + e) - r_body, e
    a = -mu / (2.0 * energy)
    return a * (1.0 + e) - r_body, a * (1.0 - e) - r_body, e


# ---------------------------------------------------------------- vehicle

def build_vehicle(stages, fairing=None, payload_mass_t=0.0):
    """Validate StageSpecs (Stage 1 first) and a FairingSpec. Returns a dict
    used by fly_ascent."""
    st = [validate_stage(s, k) for k, s in enumerate(stages)]
    if not st:
        raise ValueError("vehicle needs at least one stage")
    fair = None
    if fairing:
        fair = dict(fairing)
        if fair["diameter_m"] > 9.5:
            raise ValueError("fairing diameter_m must be <= 9.5 on Earth")
        if fair.get("mass_t") is None:
            fair["mass_t"] = 0.01 * math.pi * fair["diameter_m"] \
                * fair["length_m"]
        fair.setdefault("max_q_pa", MAX_Q_DEFAULT)
    payload = min(5000.0, max(0.0, float(payload_mass_t)))
    return {"stages": st, "fairing": fair, "payload_mass_t": payload}


def liftoff_mass_t(vehicle):
    m = sum(s["dry_mass_t"] + s["propellant_mass_t"] for s in vehicle["stages"])
    if vehicle["fairing"]:
        m += vehicle["fairing"]["mass_t"]
    return m + vehicle["payload_mass_t"]


# ---------------------------------------------------------------- flight

class _Flight:
    def __init__(self, vehicle, body, lat_deg, az_deg, elevation_m,
                 target_alt_m, atm_disp, thrust_disp, wind_disp,
                 live_shear_ms):
        self.v = vehicle
        self.body = body
        b = BODIES[body]
        self.b = b
        self.R = b["radius_km"] * 1000.0
        self.mu = b["mu"] * 1e9
        if body == "earth":
            self.v_rot = (b["rot_vel_ms"] * math.cos(math.radians(lat_deg))
                          * math.sin(math.radians(az_deg)))
        else:
            self.v_rot = b["rot_vel_ms"] * math.sin(math.radians(az_deg))
        self.elev = elevation_m
        self.atm_top = b["atm_top_km"] * 1000.0
        self.target_alt = target_alt_m
        self.atm_disp, self.thrust_disp = atm_disp, thrust_disp
        self.wind_disp, self.live_shear = wind_disp, live_shear_ms
        self.stage = 0
        self.zero_upper_telem = False
        self.fuel_t = [s["propellant_mass_t"] for s in vehicle["stages"]]
        self.fairing_on = vehicle["fairing"] is not None
        fq = vehicle["fairing"]["max_q_pa"] if vehicle["fairing"] else None
        self.max_q = fq or MAX_Q_DEFAULT

    def mass_kg(self):
        st = self.v["stages"]
        m = sum(st[k]["dry_mass_t"] + self.fuel_t[k]
                for k in range(self.stage, len(st)))
        if self.fairing_on:
            m += self.v["fairing"]["mass_t"]
        return (m + self.v["payload_mass_t"]) * 1000.0

    def engine(self, p_amb, throttle, active):
        """(thrust N, mdot kg/s, Isp_eff s, F_max N) for the current stage."""
        s = self.v["stages"][self.stage]
        eta = backpressure_eta(p_amb, s["nozzle_expansion_ratio"])
        f_max = (s["engine_count"] * s["thrust_per_engine_kn"] * 1000.0
                 * eta * self.thrust_disp)
        isp = s["isp_vac_s"] * eta
        if self.fuel_t[self.stage] <= 0.0:
            # Dry stage: the server's telemetry reports max_thrust_kn = 0 on
            # the step where the empty stage is still current (HITL #5, bp-37389:
            # the ascent script divided by it at T+133 s). isp_eff_s is zeroed
            # too: the flight_playback trace has no thrust/Isp rows, so we
            # cannot tell which of the two divided by zero; assuming both is
            # the harsher test for scripts.
            return 0.0, 0.0, 0.0, 0.0
        if throttle <= 0.0:
            return 0.0, 0.0, isp, f_max
        f = f_max * min(1.0, max(THROTTLE_FLOOR, throttle)) \
            * (active / float(s["engine_count"]))
        return f, f / (isp * G0), isp, f_max

    def aero(self, r, vr, vt):
        alt = r - self.R
        rho, p, a_snd, h = atmosphere(alt, self.body, self.elev, self.atm_disp)
        w = wind_ms(h, self.body, self.live_shear, self.wind_disp) \
            if h < self.atm_top else 0.0
        v_air_t = vt - self.v_rot * (r / self.R) - w
        v_air = math.hypot(vr, v_air_t)
        mach = v_air / a_snd
        q = 0.5 * rho * v_air * v_air
        return {"rho": rho, "p": p, "a": a_snd, "h": h, "wind": w,
                "v_air_t": v_air_t, "v_air": v_air, "mach": mach, "q": q}

    def deriv(self, y, cmd, burn_frac):
        r, th, vr, vt, m = y
        ae = self.aero(r, vr, vt)
        cd, a_ref = ascent_cd(ae["mach"], self.v["fairing"], self.fairing_on)
        drag = ae["q"] * cd * a_ref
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
        f_r, f_t = f * math.sin(pr), f * math.cos(pr)
        return [vr,
                vt / r - self.v_rot / self.R,
                (f_r + d_r) / m - self.mu / (r * r) + vt * vt / r,
                (f_t + d_t) / m - vr * vt / r,
                -mdot]

    def envelope(self, y, cmd):
        """Telemetry-style quantities and the RUD verdict for state y with
        command cmd. Returns (info dict, rud outcome or None)."""
        r, th, vr, vt, m = y
        ae = self.aero(r, vr, vt)
        cd, a_ref = ascent_cd(ae["mach"], self.v["fairing"], self.fairing_on)
        drag = ae["q"] * cd * a_ref
        f, mdot, isp, f_max = self.engine(ae["p"], cmd["throttle"],
                                          cmd["active_engines"])
        pr = math.radians(cmd["pitch_deg"])
        # non-gravitational acceleration (thrust + drag), as a vector
        ax = f * math.cos(pr) - (drag * ae["v_air_t"] / ae["v_air"]
                                 if ae["v_air"] > 1e-6 else 0.0)
        ay = f * math.sin(pr) - (drag * vr / ae["v_air"]
                                 if ae["v_air"] > 1e-6 else 0.0)
        g_load = math.hypot(ax, ay) / m / G0
        fpa = math.atan2(vr, ae["v_air_t"]) if ae["v_air"] > 15.0 \
            else math.pi / 2.0
        aoa = min(math.pi, abs(pr - fpa)) if ae["v_air"] > 40.0 else 0.0
        heat = (self.b["k_sg"] * math.sqrt(ae["rho"] / 1.5)
                * ae["v_air"] ** 3) if ae["rho"] > 0 else 0.0
        info = dict(ae, cd=cd, drag=drag, thrust=f, mdot=mdot, isp=isp,
                    f_max=f_max, g_load=g_load, aoa=aoa, fpa=fpa, heat=heat)
        rud = None
        if ae["q"] > self.max_q:
            rud = "rud_max_q"
        elif ae["q"] > 5000.0 and ae["q"] * math.sin(aoa) > 0.30 * self.max_q:
            rud = "rud_aoa_q"
        elif not self.fairing_on and heat > MAX_HEAT_UNFAIRED:
            rud = "rud_heating"
        elif g_load > MAX_G:
            rud = "rud_g_load"
        elif (f > 0 and self.v["stages"][self.stage]["vacuum_only"]
              and ae["p"] > 1000.0):
            rud = "rud_engine_atmospheric_block"
        return info, rud

    def telem(self, t, y, info, cmd):
        r, th, vr, vt, m = y
        s = self.v["stages"][self.stage]
        R, mu = self.R, self.mu
        v_rel_t = vt - self.v_rot * (r / R)
        if self.zero_upper_telem and self.stage > 0:
            info = dict(info, f_max=0.0, isp=0.0)     # see fly_ascent()
        return {
            "phase": "ascent", "body_id": self.body, "t": t,
            "alt_m": r - R, "r_m": r, "body_radius_m": R,
            "body_mu_m3_s2": mu, "body_g_ms2": self.b["g0"],
            "gravity_ms2": self.b["g0"], "local_g_ms2": mu / (r * r),
            "rot_vel_ms": self.v_rot, "escape_vel_ms": math.sqrt(2 * mu / r),
            "target_alt_m": self.target_alt, "downrange_m": th * R,
            "pad_error_m": th * R,
            "v_radial_ms": vr, "v_tangential_ms": vt,
            "v_rel_tangential_ms": v_rel_t,
            "v_surface_ms": math.hypot(vr, v_rel_t),
            "v_air_ms": info["v_air"], "wind_shear_ms": info["wind"],
            "orbital_speed_ms": math.hypot(vr, vt),
            "speed_ms": math.hypot(vr, vt),
            "mach": info["mach"], "dyn_pressure_pa": info["q"],
            "max_q_limit_pa": self.max_q, "aoa_deg": math.degrees(info["aoa"]),
            "atm_pressure_pa": info["p"], "heat_flux_wm2": info["heat"],
            "convective_heat_wm2": info["heat"], "radiative_heat_wm2": 0.0,
            "g_load": info["g_load"], "mass_t": m / 1000.0,
            "stage_idx": self.stage, "stage_fuel_t": self.fuel_t[self.stage],
            "engine_count": s["engine_count"],
            "single_engine_thrust_kn": info["f_max"] / 1000.0
            / s["engine_count"],
            "min_throttle": THROTTLE_FLOOR,
            "max_thrust_kn": info["f_max"] / 1000.0,
            "isp_eff_s": info["isp"], "nozzle_eps": s["nozzle_expansion_ratio"],
            "fairing_attached": self.fairing_on,
        }

    def insertion(self, y):
        r, _, vr, vt, _ = y
        apo, peri, e = apsides(r, vr, vt, self.mu, self.R)
        if self.atm_top > 0:
            target = max(self.target_alt, self.atm_top + 35000.0)
            min_peri = self.atm_top + 35000.0
        else:
            target = max(self.target_alt, 15000.0)
            min_peri = max(5000.0, 0.45 * self.b["parking_alt_km"] * 1000.0)
        ok = peri >= min_peri and e < 0.22 and apo < 4.0 * target
        return ok, apo, peri, e, min_peri, target


def _validate_cmd(cmd, n_engines):
    """Normalise a step() return value. Returns (cmd, error or None,
    warning or None)."""
    if not isinstance(cmd, dict):
        return None, "step() must return a dict, got %r" % (cmd,), None
    warn = None
    thr = cmd.get("throttle", 0.0)
    pitch = cmd.get("pitch_deg", 90.0)
    act = cmd.get("active_engines", n_engines)
    try:
        thr = float(thr)
        pitch = float(pitch)
    except (TypeError, ValueError):
        return None, "throttle/pitch_deg must be numbers", None
    if thr != thr or pitch != pitch:
        return None, "throttle/pitch_deg is NaN", None
    if not 0.0 <= thr <= 1.0:
        return None, "throttle %r outside 0.0 | 0.32..1.0" % thr, None
    if 0.0 < thr < THROTTLE_FLOOR:
        warn = "throttle %.3f below the 0.32 floor (clamped up)" % thr
    if not -90.0 <= pitch <= 90.0:
        return None, "pitch_deg %r outside -90..90" % pitch, None
    if not (isinstance(act, int) and not isinstance(act, bool)
            and 1 <= act <= n_engines):
        return None, "active_engines %r outside 1..%d" % (act, n_engines), None
    return {"throttle": thr, "pitch_deg": pitch, "active_engines": act,
            "stage_sep": bool(cmd.get("stage_sep", False)),
            "fairing_jettison": bool(cmd.get("fairing_jettison", False))}, \
        None, warn


def fly_ascent(step, vehicle, lat_deg=28.57, az_deg=45.0, target_alt_m=400e3,
               body="earth", elevation_m=0.0, atm_disp=1.0, thrust_disp=1.0,
               wind_disp=0.0, live_wind_shear_ms=0.0, max_time_s=1500.0,
               record_every=None, count_ops=False,
               zero_upper_stage_telem=True):
    """Fly `step` (a function, or a path/source loaded with load_vm_script)
    on `vehicle` (from build_vehicle). Returns a result dict:

      outcome            "orbit" | "rud_max_q" | "rud_aoa_q" | "rud_heating" |
                         "rud_g_load" | "rud_engine_atmospheric_block" |
                         "impact" | "script_error" | "timeout" |
                         "fuel_exhausted" (SECO at burnout outside the
                         envelope) | "no_seco_at_burnout"
      apoapsis_m, periapsis_m (altitudes), ecc, t, delta_v_expended_ms,
      propellant_used_t, peak_q_pa, peak_g, peak_heat_wm2, peak_aoa_q_pa,
      max_mem_bytes, warnings, error, history (if record_every),
      max_ops_step (if count_ops: Python line events per step, a rough proxy
      for the VM's 4,000 ops/step budget, not the same unit)

    zero_upper_stage_telem (default True): on every stage after the first,
    telemetry reports max_thrust_kn, single_engine_thrust_kn and isp_eff_s as
    0 for the whole burn (HITL #5 run 2: a script guard on those keys froze
    the S2 pitch at -35 deg, so the server evidently reports them as 0 there).
    Physics is unchanged; set False for the optimistic, documented behaviour.
    """
    if isinstance(step, str):
        step = load_vm_script(step)
    fl = _Flight(vehicle, body, lat_deg, az_deg, elevation_m, target_alt_m,
                 atm_disp, thrust_disp, wind_disp, live_wind_shear_ms)
    fl.zero_upper_telem = zero_upper_stage_telem
    y = [fl.R, 0.0, 0.0, fl.v_rot, fl.mass_kg()]
    m_start = y[4]
    t = 0.0
    mem = {}
    res = {"outcome": "timeout", "warnings": [], "error": None,
           "peak_q_pa": 0.0, "peak_g": 0.0, "peak_heat_wm2": 0.0,
           "peak_aoa_q_pa": 0.0, "delta_v_expended_ms": 0.0,
           "max_mem_bytes": 0, "history": [], "max_ops_step": 0}
    cmd = {"throttle": 0.0, "pitch_deg": 90.0,
           "active_engines": vehicle["stages"][0]["engine_count"]}
    lifted = False
    n = 0

    def finish(outcome):
        apo, peri, e = apsides(y[0], y[2], y[3], fl.mu, fl.R)
        res.update(outcome=outcome, t=t, apoapsis_m=apo, periapsis_m=peri,
                   ecc=e, propellant_used_t=(m_start - y[4]) / 1000.0
                   - _dropped_t[0], stage_idx=fl.stage,
                   fairing_attached=fl.fairing_on)
        return res

    _dropped_t = [0.0]   # dry mass + fuel dropped by staging/fairing, t

    while t < max_time_s:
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
        s = vehicle["stages"][fl.stage]
        new, err, warn = _validate_cmd(raw, s["engine_count"])
        if err:
            res["error"] = err
            return finish("script_error")
        if warn and len(res["warnings"]) < 20:
            res["warnings"].append("t=%.1f: %s" % (t, warn))

        # discrete events
        if new["fairing_jettison"] and fl.fairing_on:
            fl.fairing_on = False
            _dropped_t[0] += vehicle["fairing"]["mass_t"]
            if y[0] - fl.R + fl.elev < fl.atm_top:
                fl.max_q = MAX_Q_FAIRING_OFF
            y[4] = fl.mass_kg()
        if new["stage_sep"] and fl.stage < len(vehicle["stages"]) - 1:
            st = vehicle["stages"][fl.stage]
            _dropped_t[0] += st["dry_mass_t"] + fl.fuel_t[fl.stage]
            fl.stage += 1
            y[4] = fl.mass_kg()
            new["active_engines"] = min(
                new["active_engines"],
                vehicle["stages"][fl.stage]["engine_count"])
        cmd = new

        info, rud = fl.envelope(y, cmd)
        res["peak_q_pa"] = max(res["peak_q_pa"], info["q"])
        res["peak_g"] = max(res["peak_g"], info["g_load"])
        res["peak_heat_wm2"] = max(res["peak_heat_wm2"],
                                   info["heat"] if not fl.fairing_on else 0.0)
        res["peak_aoa_q_pa"] = max(res["peak_aoa_q_pa"],
                                   info["q"] * math.sin(info["aoa"]))
        if rud:
            return finish(rud)

        last = fl.stage == len(vehicle["stages"]) - 1
        if cmd["throttle"] < 0.01:
            ok = fl.insertion(y)[0]
            if ok and lifted:
                return finish("orbit")
            if lifted and last and fl.fuel_t[fl.stage] <= 0.0:
                return finish("fuel_exhausted")
        elif lifted and last and fl.fuel_t[fl.stage] <= 0.0:
            # burnout without SECO: the server never sees the cut-off
            return finish("no_seco_at_burnout")

        # burn fraction if the stage runs dry within this step
        _, mdot, _, _ = fl.engine(info["p"], cmd["throttle"],
                                  cmd["active_engines"])
        burn = 1.0
        if mdot > 0:
            need_t = mdot * DT / 1000.0
            if need_t > fl.fuel_t[fl.stage]:
                burn = fl.fuel_t[fl.stage] / need_t

        y0 = list(y)
        k1 = fl.deriv(y0, cmd, burn)
        k2 = fl.deriv([a + 0.5 * DT * b for a, b in zip(y0, k1)], cmd, burn)
        k3 = fl.deriv([a + 0.5 * DT * b for a, b in zip(y0, k2)], cmd, burn)
        k4 = fl.deriv([a + DT * b for a, b in zip(y0, k3)], cmd, burn)
        y = [a + DT / 6.0 * (b + 2 * c + 2 * d + e)
             for a, b, c, d, e in zip(y0, k1, k2, k3, k4)]
        burned_t = (y0[4] - y[4]) / 1000.0
        if burned_t > 0.0:
            # exact for a constant Isp over the step (backpressure varies a
            # little in the lower atmosphere; Isp at the step start is used)
            res["delta_v_expended_ms"] += info["isp"] * G0 * math.log(
                y0[4] / y[4])
        fl.fuel_t[fl.stage] = max(0.0, fl.fuel_t[fl.stage] - burned_t)
        if fl.fuel_t[fl.stage] < 1e-9:
            fl.fuel_t[fl.stage] = 0.0
        y[4] = fl.mass_kg()
        t += DT
        n += 1
        if y[0] - fl.R > 1.0:
            lifted = True
        if y[0] < fl.R - 1.0 or (lifted and y[0] < fl.R):
            return finish("impact")
        if record_every and n % record_every == 0:
            res["history"].append(dict(telem, throttle=cmd["throttle"],
                                       pitch_deg=cmd["pitch_deg"]))

    info, rud = fl.envelope(y, cmd)
    if rud:
        return finish(rud)
    return finish("timeout")


def dispersion_cases(n, seed=1):
    """n dispersion samples {atm_disp, thrust_disp, wind_disp} drawn
    uniformly from the sim's ranges, plus the four corners first."""
    rng = random.Random(seed)
    corners = [dict(atm_disp=a, thrust_disp=t, wind_disp=w)
               for a, t, w in ((1.015, 0.99, 1.0), (0.985, 1.01, -1.0),
                               (1.015, 0.99, -1.0), (0.985, 0.99, 1.0))]
    out = corners[:n]
    while len(out) < n:
        out.append(dict(atm_disp=rng.uniform(0.985, 1.015),
                        thrust_disp=rng.uniform(0.99, 1.01),
                        wind_disp=rng.uniform(-1.0, 1.0)))
    return out


def sweep(step, vehicle, cases, **kw):
    """Fly every case; returns (pass_count, results)."""
    if isinstance(step, str):
        step = load_vm_script(step)
    results = []
    for c in cases:
        args = dict(kw)
        args.update(c)
        results.append(fly_ascent(step, vehicle, **args))
    return sum(1 for r in results if r["outcome"] == "orbit"), results
