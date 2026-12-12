import math

# Ascent flight software for the Space Race onboard VM (/docs/flight-vm).
# Upload as-is with upload_flight_software / the flight stand `script`.
# Test locally first:
#   python3 tools/lint_vm.py flight_sw/ascent.py
#   python3 examples/ascent2d_demo.py --seeds 24
#
# Guidance:
#   1. vertical rise, then a small pitch kick
#   2. zero-angle-of-attack gravity turn while the air is thick
#   3. closed-loop climb: steer the radial speed towards the speed needed to
#      coast up to the target altitude, so the burn ends near-circular there
#   4. explicit SECO once the vis-viva orbit is inside the insertion envelope
# Throttle: Max-Q bucket from dyn_pressure_pa, and an axial-g limit that
# drops engines when the 0.32 throttle floor is not enough.
# Staging when the stage runs dry; fairing jettison above the atmosphere.
# On the stage_sep step (and whenever max_thrust_kn or isp_eff_s is 0, which
# the server reports for the empty stage) no thrust-based guidance is
# computed: the last good pitch is held and throttle stays 1.0 so the next
# stage lights (HITL #5: dividing by max_thrust_kn = 0 at T+133 s).

# ---- tunables ----------------------------------------------------------
N_STAGES = 2            # stages on the vehicle (no telem key for this)
KICK_SPEED = 60.0       # m/s surface speed at which the pitch kick starts
KICK_PER_TWR = 4.7      # deg of pitch kick per unit of (liftoff TWR - 1): a
KICK_MIN = 1.0          # low-TWR vehicle (Starter Lifter, 1.45) turns over
KICK_MAX = 5.0          # much sooner under gravity and needs a small kick
GUIDE_ALT = 25000.0     # m, leave the zero-aoa gravity turn above this
S1_BEND = 5.0           # deg below prograde for lower stages above GUIDE_ALT
S1_PITCH_MIN = 0.0      # deg, lower-stage pitch floor
T_GO_MIN = 15.0         # s, stop re-solving the law closer to burnout than this
PITCH_MIN = -35.0       # deg, final-stage pitch limits
PITCH_MAX = 25.0
Q_SOFT = 0.70           # start throttling at this fraction of max Q
AOA_Q_FRAC = 0.22       # keep Q * sin(aoa) below this fraction of max Q
G_MAX = 11.5            # g, axial-load target (RUD at 13 g)
ATM_TOP = 110000.0      # m, Earth; fairing goes after this
PERI_MARGIN = 15000.0   # m above the minimum safe periapsis
SECO_PERI_FRAC = 0.92   # SECO when periapsis >= this fraction of target,
SECO_APO_FRAC = 1.25    # or apoapsis >= this fraction (overshooting),
                        # or the speed is already circular at this radius
ISP_PRIOR = 440.0       # s, used only if the live stage reports isp_eff_s = 0


def apsides(telem):
    r = telem["r_m"]
    rb = telem["body_radius_m"]
    mu = telem["body_mu_m3_s2"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    energy = 0.5 * (vr * vr + vt * vt) - mu / r
    h = r * vt
    disc = 1.0 + 2.0 * energy * h * h / (mu * mu)
    e = 0.0
    if disc > 0.0:
        e = sqrt(disc)
    if energy >= 0.0:
        return [1.0e12, h * h / mu / (1.0 + e) - rb, e]
    a = -mu / (2.0 * energy)
    return [a * (1.0 + e) - rb, a * (1.0 - e) - rb, e]


def step(telem, mem):
    alt = telem["alt_m"]
    q = telem["dyn_pressure_pa"]
    max_q = telem["max_q_limit_pa"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    r = telem["r_m"]
    mass = telem["mass_t"]
    n_eng = telem["engine_count"]
    f_max = telem["max_thrust_kn"]
    v_air = telem["v_air_ms"]
    target = max(telem["target_alt_m"], ATM_TOP + 35000.0)
    min_peri = ATM_TOP + 35000.0

    if mem.get("seps", -1) == -1:
        mem["seps"] = 0
        mem["kick"] = clamp(KICK_PER_TWR * (f_max / (mass * telem["local_g_ms2"]) - 1.0),
                            KICK_MIN, KICK_MAX)

    ap = apsides(telem)
    apo = ap[0]
    peri = ap[1]
    ecc = ap[2]

    # ---- SECO ----------------------------------------------------------
    good = peri >= min_peri + PERI_MARGIN and ecc < 0.2 and apo < 3.5 * target
    # cut off once the orbit is good AND circular enough, or it is about to
    # overshoot, or the last stage is nearly dry
    if good and (peri >= SECO_PERI_FRAC * target or apo >= SECO_APO_FRAC * target
                 or vt * vt * r >= telem["body_mu_m3_s2"] * 1.0
                 or mem.get("last_dregs", False)):
        mem["seco"] = True
    if mem.get("seps", 0) >= N_STAGES - 1 and telem["stage_fuel_t"] <= 0.0:
        mem["seco"] = True                  # burnout: nothing left to steer
    if mem.get("seco", False):
        return {"throttle": 0.0, "pitch_deg": 0.0}

    # ---- staging and fairing --------------------------------------------
    stage_sep = False
    if telem["stage_fuel_t"] <= 0.0 and mem["seps"] < N_STAGES - 1:
        stage_sep = True
        mem["seps"] = mem["seps"] + 1
    last_stage = mem["seps"] >= N_STAGES - 1
    # telemetry of a dry stage reports zero thrust / Isp: no guidance math.
    # A LIVE stage that reads zero (seen/feared on the hydrolox S2) is
    # estimated instead: thrust from the measured g_load of the last command,
    # Isp from ISP_PRIOR.
    isp = telem["isp_eff_s"]
    estimated = False
    if telem["stage_fuel_t"] > 0.0 and mass > 0.0 and mem.get("f_frac", 0.0) > 0.0:
        if f_max <= 0.0:
            f_max = telem["g_load"] * 9.80665 * mass / mem["f_frac"]
            estimated = True
        if isp <= 0.0:
            isp = ISP_PRIOR
            estimated = True
    thrust_ok = f_max > 0.0 and isp > 0.0 and mass > 0.0
    guide = thrust_ok and not stage_sep
    # (on the separation step stage_fuel_t still describes the empty stage)
    if last_stage and not stage_sep and telem["stage_fuel_t"] < 0.02 * mass:
        mem["last_dregs"] = True
    jettison = telem["fairing_attached"] and alt > ATM_TOP + 2000.0

    # ---- pitch -----------------------------------------------------------
    # Gravity turn on the surface-relative flight-path angle (wind can't
    # stall it); the air-relative angle only bounds the angle of attack.
    v_rel_t = telem["v_rel_tangential_ms"]
    v_surf = telem["v_surface_ms"]
    fpa = 90.0
    if v_surf > 15.0:
        fpa = degrees(atan2(vr, v_rel_t))
    fpa_air = fpa
    if v_air > 15.0:
        fpa_air = degrees(atan2(vr, v_rel_t - telem["wind_shear_ms"]))
    if not guide and mem.get("pitch_ok", False):
        pitch = mem["pitch"]                # hold the last good pitch
    elif v_surf < KICK_SPEED:
        pitch = 90.0
    elif not mem.get("kicked", False):
        pitch = 90.0 - mem["kick"]          # hold the kick until the turn
        if fpa <= 90.0 - mem["kick"]:       # has actually developed
            mem["kicked"] = True
    elif alt < GUIDE_ALT:
        pitch = fpa
    elif not last_stage:
        # lower stages: open-loop bent gravity turn, flatter than prograde
        pitch = clamp(fpa - S1_BEND, S1_PITCH_MIN, 90.0)
        if q > 500.0 and max_q > 0.0:
            allow = degrees(asin(clamp(AOA_Q_FRAC * max_q / q, 0.0, 1.0)))
            pitch = clamp(pitch, fpa_air - allow, fpa_air + allow)
    else:
        # Linear radial-acceleration law (PEG-like): pick a_r(t) = A + B t so
        # that over the time to go T the radial speed reaches 0 exactly at
        # the target altitude. T comes from the rocket equation for the
        # horizontal speed still missing.
        # (only reached with f_max, isp_eff_s and mass > 0: see `guide`)
        g_net = telem["local_g_ms2"] - vt * vt / r
        dh = target - alt
        a_thr = f_max * 1000.0 / (mass * 1000.0)
        if a_thr < 0.1:
            a_thr = 0.1
        v_circ = sqrt(telem["body_mu_m3_s2"] / (telem["body_radius_m"] + target))
        ve = isp * 9.80665
        dv = max(0.0, v_circ - vt)
        t_go = mass * 1000.0 * ve / (f_max * 1000.0) * (1.0 - exp(-dv / ve))
        t_go = max(T_GO_MIN, t_go)
        b = (6.0 * vr * t_go - 12.0 * dh) / (t_go * t_go * t_go)
        a_net = -vr / t_go - 0.5 * b * t_go
        a_r = a_net + g_net
        pitch = degrees(asin(clamp(a_r / a_thr, -0.95, 0.95)))
        pitch = clamp(pitch, PITCH_MIN, PITCH_MAX)
        # stay inside the Q * sin(aoa) envelope while the air still matters
        if q > 500.0 and max_q > 0.0:
            allow = degrees(asin(clamp(AOA_Q_FRAC * max_q / q, 0.0, 1.0)))
            pitch = clamp(pitch, fpa_air - allow, fpa_air + allow)
    pitch = clamp(pitch, -90.0, 90.0)
    if guide:
        mem["pitch"] = pitch
        mem["pitch_ok"] = True

    # ---- throttle ----------------------------------------------------------
    thr = 1.0
    if max_q > 0.0 and q > Q_SOFT * max_q:
        thr = 1.0 - (q - Q_SOFT * max_q) / ((0.95 - Q_SOFT) * max_q)
    a_full = 0.0                            # no g limit without live thrust data
    if thrust_ok:
        a_full = f_max * 1000.0 / (mass * 1000.0) / 9.80665
    engines = n_eng
    if a_full * thr > G_MAX:
        thr = G_MAX / a_full
        if thr < 0.32:
            engines = int(floor(n_eng * G_MAX / (a_full * 0.32)))
            if engines < 1:
                engines = 1
            thr = clamp(G_MAX * n_eng / (a_full * engines), 0.32, 1.0)
    thr = clamp(thr, 0.32, 1.0)

    mem["f_frac"] = thr * engines / max(1, n_eng)
    cmd = {"throttle": thr, "pitch_deg": pitch, "stage_sep": stage_sep,
           "fairing_jettison": jettison}
    if not stage_sep and thrust_ok and not estimated:
        # engine_count still describes the old stage on the separation step;
        # with no live thrust data leave the engines as they are
        cmd["active_engines"] = engines
    return cmd
