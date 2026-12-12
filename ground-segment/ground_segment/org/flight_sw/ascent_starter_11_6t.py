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
# HITL #5 lessons (runs 1-4): the upper-stage closed-loop law (flight_sw/ascent_peg.py,
# twin-only) flew fine in the twin, whose S1/S2 trajectory matches the server to <1%,
# but on the server its S2 pitch came out as +25 (PITCH_MAX) for the first ~60 s and
# then -35, i.e. as if its thrust-acceleration / target inputs were several times
# off; the cause could not be pinned from the 9-row trace. So the upper stage now
# flies an OPEN-LOOP pitch schedule S2_T/S2_P (seconds since separation -> deg),
# generated in the twin by tools/gen_s2_schedule.py from that law, and the ONLY
# closed loop left is SECO on the vehicle's own apsides (r, vr, vt only). Nothing
# in the upper stage depends on max_thrust_kn, isp_eff_s, g_load or target_alt_m.
# Regenerate S2_T/S2_P for any other vehicle (different stages / propellant).
# Only the actual stage_sep step holds the last pitch (throttle 1.0, no
# active_engines key, so the new stage lights).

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
PITCH_MIN = -35.0       # deg, final-stage pitch limits
PITCH_MAX = 25.0
# S2 pitch schedule: seconds since stage separation -> pitch, deg (twin nominal
# for bp-37389: S1 300 t, S2 60 t, 10 t payload; see tools/gen_s2_schedule.py)
S2_T = [0.0, 10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0, 110.0, 120.0, 130.0, 140.0, 150.0, 160.0, 170.0, 180.0, 190.0, 200.0, 210.0, 220.0, 230.0, 240.0, 250.0, 260.0, 270.0, 280.0, 290.0, 300.0, 310.0, 320.0, 330.0, 340.0, 350.0]
S2_P = [5.40, 7.78, 7.77, 6.20, 6.25, 6.58, 6.96, 7.32, 7.66, 7.96, 8.22, 8.43, 8.60, 8.73, 8.80, 8.83, 8.82, 8.75, 8.63, 8.47, 8.26, 8.00, 7.69, 7.33, 6.92, 6.47, 5.97, 5.42, 4.83, 4.20, 3.53, 2.81, 2.07, 1.29, 1.29, 1.29]
S2_V = [1433, 1358, 1287, 1215, 1144, 1076, 1009, 944, 881, 821, 763, 706, 652, 600, 550, 503, 457, 414, 373, 334, 297, 262, 229, 199, 170, 144, 120, 98, 79, 61, 46, 32, 21, 12, 5, 1]
KR_TRIM = 0.06         # deg of pitch per m/s of radial-speed error vs the table
TRIM_MAX = 12.0         # deg, trim limit
Q_SOFT = 0.70           # start throttling at this fraction of max Q
AOA_Q_FRAC = 0.22       # keep Q * sin(aoa) below this fraction of max Q
G_MAX = 11.5            # g, axial-load target (RUD at 13 g)
ATM_TOP = 110000.0      # m, Earth; fairing goes after this
PERI_MARGIN = 15000.0   # m above the minimum safe periapsis
SECO_PERI_FRAC = 0.92   # SECO when periapsis >= this fraction of target,
SECO_APO_FRAC = 1.25    # or apoapsis >= this fraction (overshooting),
                        # or the speed is already circular at this radius


def rd(telem, mem, key, default):
    # telem[key], else the last good value of that key, else default. Never raises:
    # HITL #5 flight 2 died at T+0 on KeyError body_mu_m3_s2 (the server omitted it).
    # (No docstrings: the flight VM's parser rejects triple-quoted strings.)
    v = telem.get(key)
    if v == None:
        return mem.get("L_" + key, default)
    mem["L_" + key] = v
    return v


def apsides(r, rb, mu, vr, vt):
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


def s2_interp(tab, ts):
    """Piecewise-linear value of table `tab` (same grid as S2_T) at ts seconds."""
    n = len(S2_T)
    if ts <= S2_T[0]:
        return tab[0]
    i = 1
    while i < n:
        if ts <= S2_T[i]:
            f = (ts - S2_T[i - 1]) / (S2_T[i] - S2_T[i - 1])
            return tab[i - 1] + (tab[i] - tab[i - 1]) * f
        i = i + 1
    return tab[n - 1]


def step(telem, mem):
    rb = rd(telem, mem, "body_radius_m", 6371000.0)
    mu = rd(telem, mem, "body_mu_m3_s2", 3.986004418e14)
    r = rd(telem, mem, "r_m", rb)
    if r < 1000.0:
        r = rb
    if mu <= 0.0:
        mu = 3.986004418e14
    alt = rd(telem, mem, "alt_m", r - rb)
    q = rd(telem, mem, "dyn_pressure_pa", 0.0)
    max_q = rd(telem, mem, "max_q_limit_pa", 52000.0)
    vr = rd(telem, mem, "v_radial_ms", 0.0)
    vt = rd(telem, mem, "v_tangential_ms", 465.0)
    mass = rd(telem, mem, "mass_t", 0.0)
    n_eng = rd(telem, mem, "engine_count", 0)
    f_max = rd(telem, mem, "max_thrust_kn", 0.0)
    v_air = rd(telem, mem, "v_air_ms", 0.0)
    local_g = rd(telem, mem, "local_g_ms2", mu / (r * r))
    fuel = rd(telem, mem, "stage_fuel_t", 1.0)
    fairing = rd(telem, mem, "fairing_attached", True)
    v_rel_t = rd(telem, mem, "v_rel_tangential_ms", vt - 465.0)
    v_surf = rd(telem, mem, "v_surface_ms", sqrt(vr * vr + v_rel_t * v_rel_t))
    wind = rd(telem, mem, "wind_shear_ms", 0.0)
    t_now = telem.get("t")
    if t_now == None:
        t_now = mem.get("t_last", -0.5) + 0.5
    mem["t_last"] = t_now
    target = TARGET_ALT
    min_peri = ATM_TOP + 35000.0

    if mem.get("seps", -1) == -1:
        mem["seps"] = 0
        mem["kick"] = KICK_MAX              # no thrust key at liftoff: biggest kick
    if not mem.get("kick_ok", False) and f_max > 0.0 and mass > 0.0 and v_surf < KICK_SPEED:
        # calibrate to the measured liftoff TWR as soon as thrust and mass are known (first
        # step, or a later one if the first step's telemetry was missing keys)
        mem["kick_ok"] = True
        mem["kick"] = clamp(KICK_MAX - KICK_PER_TWR * (TWR_FULL - f_max / (mass * local_g)),
                            KICK_MIN, KICK_MAX)

    ap = apsides(r, rb, mu, vr, vt)
    apo = ap[0]
    peri = ap[1]
    ecc = ap[2]

    # ---- SECO ----------------------------------------------------------
    good = peri >= min_peri + PERI_MARGIN and ecc < 0.2 and apo < 3.5 * target
    # cut off once the orbit is good AND circular enough, or it is about to
    # overshoot, or the last stage is nearly dry
    if good and (peri >= SECO_PERI_FRAC * target or apo >= SECO_APO_FRAC * target
                 or vt * vt * r >= mu * 1.0
                 or mem.get("last_dregs", False)):
        mem["seco"] = True
    if mem.get("seps", 0) >= N_STAGES - 1 and fuel <= 0.0:
        mem["seco"] = True                  # burnout: nothing left to steer
    if mem.get("seco", False):
        return {"throttle": 0.0, "pitch_deg": 0.0}

    # ---- staging and fairing --------------------------------------------
    stage_sep = False
    if fuel <= 0.0 and mem["seps"] < N_STAGES - 1:
        stage_sep = True
        mem["seps"] = mem["seps"] + 1
    last_stage = mem["seps"] >= N_STAGES - 1
    # Lower-stage thrust acceleration (kN / t = m/s^2) for the g limit only;
    # the upper stage never reads max_thrust_kn / isp_eff_s / g_load.
    a_cat = 0.0
    if f_max > 0.0 and mass > 0.0:
        a_cat = f_max / mass
    guide = not stage_sep and mass > 0.0
    # (on the separation step stage_fuel_t still describes the empty stage)
    if last_stage and not stage_sep and fuel < 0.02 * mass:
        mem["last_dregs"] = True
    jettison = fairing and alt > ATM_TOP + 2000.0

    # ---- pitch -----------------------------------------------------------
    # Gravity turn on the surface-relative flight-path angle (wind can't
    # stall it); the air-relative angle only bounds the angle of attack.
    fpa = 90.0
    if v_surf > 15.0:
        fpa = degrees(atan2(vr, v_rel_t))
    fpa_air = fpa
    if v_air > 15.0:
        fpa_air = degrees(atan2(vr, v_rel_t - wind))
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
        # Open-loop schedule from stage separation (twin-generated).
        if mem.get("t_sep", -1.0) < 0.0:
            pitch = clamp(fpa, PITCH_MIN, PITCH_MAX)    # never saw a separation
        else:
            ts = t_now - mem["t_sep"] - 0.5
            pitch = s2_interp(S2_P, ts)
            # trim: climbing too slowly -> pitch up, too fast -> down (vr only)
            pitch = pitch + clamp(KR_TRIM * (s2_interp(S2_V, ts) - vr), -TRIM_MAX, TRIM_MAX)
        pitch = clamp(pitch, PITCH_MIN, PITCH_MAX)
    pitch = clamp(pitch, -90.0, 90.0)
    if guide:
        mem["pitch"] = pitch
        mem["pitch_ok"] = True

    # ---- throttle ----------------------------------------------------------
    thr = 1.0
    if max_q > 0.0 and q > Q_SOFT * max_q:
        thr = 1.0 - (q - Q_SOFT * max_q) / ((0.95 - Q_SOFT) * max_q)
    a_full = a_cat / 9.80665                # g at full throttle
    engines = n_eng
    if not last_stage and a_full * thr > G_MAX:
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
        mem["L_engine_count"] = 0           # the remembered count belongs to the old stage
        mem["t_sep"] = t_now           # the upper-stage schedule starts here
    else:
        # engine_count still describes the old stage on the separation step
        if telem.get("engine_count") != None and n_eng > 0:
            # only with a count read THIS step (a remembered one may be the previous stage's)
            cmd["active_engines"] = engines
    return cmd
