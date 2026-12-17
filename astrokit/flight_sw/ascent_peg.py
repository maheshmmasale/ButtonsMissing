# REFERENCE ONLY (twin): the closed-loop PEG-like upper-stage law. Do NOT upload.
# HITL #5 runs 2-4: it behaved in the twin (whose S1/S2 trajectory matches the server
# to <1%) but flew a different S2 pitch on the server, cause unknown. flight_sw/ascent.py
# flies a table generated from this law by tools/gen_s2_schedule.py instead.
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
# HITL #5 lessons: the server's max_thrust_kn / isp_eff_s are 0 on the empty
# stage (run 1: the guidance divided by them), so the guidance does NOT depend
# on either key: thrust acceleration is measured from g_load and the throttle
# commanded last step, and the exhaust speed comes from a measured 10 s window
# (default ISP_DEFAULT). It does not depend on telem target_alt_m either (runs
# 2 and 3: the S2 pitch swung between its limits as if the target moved); it
# flies TARGET_ALT. Only the actual stage_sep step holds the last pitch
# (throttle 1.0, no active_engines key, so the new stage lights).

# ---- tunables ----------------------------------------------------------
N_STAGES = 2            # stages on the vehicle (no telem key for this)
KICK_SPEED = 60.0       # m/s surface speed at which the pitch kick starts
KICK_MAX = 5.0          # deg, kick at or above TWR_FULL (bp-37389)
TWR_FULL = 1.74         # liftoff TWR (telem max_thrust_kn / weight, sea level) of bp-37389
KICK_PER_TWR = 7.65     # deg less kick per unit of TWR below TWR_FULL: a low-TWR vehicle
KICK_MIN = 1.0          # (Starter Lifter 1.22 -> 1 deg) turns over sooner under gravity
GUIDE_ALT = 25000.0     # m, leave the zero-aoa gravity turn above this
TARGET_ALT = 280000.0   # m, the orbit this script flies to. It IGNORES telem
                        # target_alt_m: HITL #5 runs 2-3 showed the guidance
                        # swinging with that key (pitch pinned at -35 / +25 as if
                        # the target were 220 km, then 400 km). Success only needs
                        # periapsis >= 145 km, e < 0.22, apoapsis < 4 x the
                        # server's target (>= 580 km), so any 200-350 km orbit
                        # passes. Raise it for a higher parking orbit.
S1_BEND = 12.0          # deg below prograde for lower stages above GUIDE_ALT
                        # (5 deg, tuned for 400 km, left the stack too high for
                        # a 220-280 km orbit: run 2 suborbital)
S1_PITCH_MIN = 0.0      # deg, lower-stage pitch floor
ISP_DEFAULT = 385.0     # s, upper-stage Isp for t_go (run 2 measured ~387 s)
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


def apsides(telem):
    r = telem["r_m"]
    rb = telem["body_radius_m"]
    mu = telem.get("body_mu_m3_s2", 3.986004418e14)   # server omits it at T+0 (HITL #5); Earth default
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
    target = TARGET_ALT
    min_peri = ATM_TOP + 35000.0

    if mem.get("seps", -1) == -1:
        mem["seps"] = 0
        mem["kick"] = KICK_MAX              # no thrust key at liftoff: biggest kick
        if f_max > 0.0 and mass > 0.0:
            mem["kick"] = clamp(KICK_MAX - KICK_PER_TWR * (TWR_FULL - f_max / (mass * telem["local_g_ms2"])),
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
                 or vt * vt * r >= telem.get("body_mu_m3_s2", 3.986004418e14) * 1.0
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
    # Thrust acceleration at full throttle, m/s^2, WITHOUT max_thrust_kn /
    # isp_eff_s (the server reports 0 for them on the dry and upper stages):
    # g_load is the measured thrust + drag load, the last commanded throttle
    # (x engine fraction) says how much of full thrust produced it.
    thr_prev = mem.get("thr_eff", 1.0)
    if thr_prev < 0.32:
        thr_prev = 0.32
    a_meas = 0.0
    g_meas = telem["g_load"]
    if g_meas > 0.05:
        a_meas = g_meas * 9.80665 / thr_prev
    a_cat = 0.0
    if f_max > 0.0 and mass > 0.0:
        a_cat = f_max / mass                # kN / t = m/s^2 (fallback only)
    a_last = mem.get("a_thr", 0.0)
    guide = not stage_sep and mass > 0.0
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
    if stage_sep:
        pitch = fpa                         # prograde if nothing is held yet
        if mem.get("pitch_ok", False):
            pitch = mem["pitch"]            # hold the last good pitch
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
        g_net = telem["local_g_ms2"] - vt * vt / r
        dh = target - alt
        a_thr = a_meas
        if a_thr <= 0.0:
            a_thr = a_last
        if a_thr <= 0.0:
            a_thr = a_cat
        if a_thr < 0.1:
            a_thr = 0.1
        mem["a_thr"] = a_thr
        v_circ = sqrt(telem.get("body_mu_m3_s2", 3.986004418e14) / (telem["body_radius_m"] + target))
        # Exhaust speed: ISP_DEFAULT until a 10 s window of the last stage
        # gives measured thrust / mass flow (so a hydrolox upper stage works).
        ve = mem.get("ve", ISP_DEFAULT * 9.80665)
        t_now = telem["t"]
        if mem.get("w_n", 0) == 0:
            mem["w_t"] = t_now
            mem["w_m"] = mass
            mem["w_f"] = 0.0
            mem["w_n"] = 0
        mem["w_f"] = mem["w_f"] + g_meas * 9.80665 * mass * 1000.0
        mem["w_n"] = mem["w_n"] + 1
        if t_now - mem["w_t"] >= 10.0:
            mdot = (mem["w_m"] - mass) * 1000.0 / (t_now - mem["w_t"])
            if mdot > 0.0:
                ve_m = mem["w_f"] / mem["w_n"] / mdot
                if ve_m > 2500.0 and ve_m < 5200.0:
                    ve = 0.5 * ve + 0.5 * ve_m
                    mem["ve"] = ve
            mem["w_n"] = 0
        dv = max(0.0, v_circ - vt)
        t_go = ve / a_thr * (1.0 - exp(-dv / ve))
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
    a_full = a_cat / 9.80665                # g at full throttle
    if a_full <= 0.0:
        a_full = a_meas / 9.80665           # measured when the key reads 0
    engines = n_eng
    if a_full * thr > G_MAX:
        thr = G_MAX / a_full
        if thr < 0.32:
            engines = int(floor(n_eng * G_MAX / (a_full * 0.32)))
            if engines < 1:
                engines = 1
            thr = clamp(G_MAX * n_eng / (a_full * engines), 0.32, 1.0)
    thr = clamp(thr, 0.32, 1.0)

    cmd = {"throttle": thr, "pitch_deg": pitch, "stage_sep": stage_sep,
           "fairing_jettison": jettison}
    if stage_sep:
        mem["thr_eff"] = 1.0                # new stage: all engines, full
        mem["w_n"] = 0                      # restart the Isp window
    else:
        # engine_count still describes the old stage on the separation step
        cmd["active_engines"] = engines
        if n_eng > 0:
            mem["thr_eff"] = thr * engines / n_eng
    return cmd
