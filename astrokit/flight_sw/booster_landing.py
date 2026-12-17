import math

# Stage-1 recovery flight software for the Space Race onboard VM
# (/docs/flight-vm, phase booster_landing). Upload as the flight stand
# `script` (standalone booster_landing) or `booster_script` (runs after SECO
# on an ascent). Test locally first:
#   python3 tools/lint_vm.py --strict flight_sw/booster_landing.py
#   python3 tests/test_landing.py
#
# Guidance:
#   1. boostback: horizontal burn until the predicted impact point (a small
#      drag-aware ballistic predictor, below) is on the target
#   2. coast; re-trim above the atmosphere if the prediction drifts
#   3. entry burn: retrograde (air-relative), tilted to keep the predicted
#      impact on the target, until the air speed is low enough for Max-Q
#   4. landing burn: suicide burn started from the stopping distance
#      computed from max_thrust_kn / mass_t / local_g_ms2; vertical speed
#      law v^2 / 2h, horizontal ZEM/ZEV law onto the target, last metres
#      vertical at a fixed sink rate
# pitch_deg convention here: +90 up, 0 towards +downrange, 180 back towards
# the pad. Nothing is retrograde by default: every pitch is computed.

# ---- tunables ----------------------------------------------------------
TARGET_DR = 300000.0    # m downrange of the landing point: 0 = RTLS pad,
                        # else the droneship (ASDS, 20..680 km)
PROP_S1_T = 300.0       # Stage-1 propellant capacity (sets the drag area)
CD = 1.15               # booster recovery drag coefficient (docs)
RHO0 = 1.225            # atmosphere (Earth) for the impact predictor
H_SCALE = 8400.0
ATM_TOP = 110000.0
PRED_DIV = 4.0          # predictor step = time left / PRED_DIV (fewer ops:
                        # lower it; peak ~2,400 bytecodes/step as tuned)
PRED_DT_MIN = 6.0       # s, smallest predictor step (raise to cut ops)
PRED_MAX_IT = 10        # predictor iteration cap (VM budget: 4,000 ops/step)
G_LIM = 11.5            # g, keep below the 14.5 g RUD limit
BOOST_TOL = 400.0       # m, boostback done when the predicted miss is below
RETRIM = 2500.0         # m, re-trim above RETRIM_ALT if the miss grows past
RETRIM_ALT = 45000.0
ENTRY_ALT = 45000.0     # m, entry burn window starts below this
Q_ENTRY = 50000.0       # Pa: burn until the predicted ballistic peak Q is
                        # below this (RUD at 72 kPa)
ENTRY_V = 450.0         # m/s air speed: the entry burn ends below this anyway
TRIM_ALT = 12000.0      # m, impact-point trims after the entry burn above
TRIM_TOL = 250.0        # m, predicted miss that triggers a trim
ENTRY_ENG = 3           # engines for the entry burn
ENTRY_GAIN = 600.0      # m of predicted miss per unit of steering
ENTRY_TILT = 1.0        # max horizontal steering component in the entry burn
LAND_ENG = 2            # engines the landing-burn start is planned on
LAND_FRAC = 0.70        # plan the landing burn at this fraction of thrust
LAND_ALT_MAX = 8000.0   # m, never start the landing burn above this (drag
                        # does the braking higher up)
LAND_MARGIN = 120.0     # m extra height before the landing burn starts
TD_SPEED = 1.2          # m/s touchdown sink rate
FINAL_ALT = 12.0        # m, below this: vertical, constant sink rate
TILT_MAX = 22.0         # deg max tilt from retro/vertical in the landing burn


def air_density(h):
    if h >= ATM_TOP:
        return 0.0
    hh = max(0.0, h)
    he = 1.04 * H_SCALE
    if hh >= 12000.0:
        he = 0.90 * H_SCALE
    return RHO0 * exp(-hh / he) * clamp((ATM_TOP - hh) / 6000.0, 0.0, 1.0)


def predict_impact(telem):
    # Ballistic fall with drag, gravity and the rotating-frame terms, in
    # coarse steps (each 1/PRED_DIV of the time left). Returns
    # [downrange of the alt = 0 crossing, peak dynamic pressure on the way].
    h = telem["alt_m"]
    x = telem["downrange_m"]
    vz = telem["v_radial_ms"]
    vx = telem["v_rel_tangential_ms"]
    rb = telem["body_radius_m"]
    mu = telem.get("body_mu_m3_s2", 3.986004418e14)   # server omits it at T+0 (HITL #5); Earth default
    vrot = telem["rot_vel_ms"]
    k = 0.5 * CD * clamp(6.5 + 0.045 * PROP_S1_T, 7.0, 28.0) \
        / (telem["mass_t"] * 1000.0)
    i = 0
    qmax = 0.0
    while h > 0.0 and i < PRED_MAX_IT:
        r = rb + h
        vt = vx + vrot * r / rb
        v = sqrt(vx * vx + vz * vz)
        fz = vz * vz + 2.0 * (mu / (r * r)) * h
        t_left = (vz + sqrt(fz)) / (mu / (r * r))
        dt = clamp(t_left / PRED_DIV, PRED_DT_MIN, 12.0)
        rho = air_density(h + 0.5 * vz * dt)
        qmax = max(qmax, 0.5 * rho * v * v)
        damp = exp(-k * rho * v * dt)
        vz1 = (vz + (-mu / (r * r) + vt * vt / r) * dt) * damp
        vx1 = (vx - vz * vt / r * dt - vrot * vz / rb * dt) * damp
        dh = 0.5 * (vz + vz1) * dt
        if h + dh <= 0.0:
            f = h / (-dh)
            return [x + 0.5 * (vx + vx1) * dt * f * rb / r, qmax]
        h = h + dh
        x = x + 0.5 * (vx + vx1) * dt * rb / r
        vz = vz1
        vx = vx1
        i += 1
    return [x, qmax]


def engines_for(telem, accel_g):
    # number of engines whose full thrust stays below accel_g
    f1 = telem["single_engine_thrust_kn"]
    n = int(floor(accel_g * 9.80665 * telem["mass_t"] / max(f1, 0.001)))
    return int(clamp(n, 1, telem["engine_count"]))


def step(telem, mem):
    alt = telem["alt_m"]
    vz = telem["v_radial_ms"]
    vx = telem["v_rel_tangential_ms"]
    g = telem["local_g_ms2"]
    mass = telem["mass_t"]
    f1 = telem["single_engine_thrust_kn"]
    n_all = telem["engine_count"]
    x_err = telem["downrange_m"] - TARGET_DR
    ph = mem.get("ph", 0)

    # retrograde (surface-relative) direction as a pitch angle
    retro = 90.0
    if telem["v_surface_ms"] > 1.0:
        retro = degrees(atan2(-vz, -vx))

    # ---- landing burn trigger: stopping distance on LAND_ENG engines ------
    if ph == 3 and vz < 0.0:
        a_plan = LAND_FRAC * f1 * min(LAND_ENG, n_all) / mass - g
        if a_plan > 0.5:
            v2 = vz * vz + vx * vx
            if alt < LAND_ALT_MAX and \
                    alt <= v2 / (2.0 * a_plan) + LAND_MARGIN + 2.0 * abs(vz):
                ph = 4

    cmd = {"throttle": 0.0, "pitch_deg": retro}

    # one impact prediction per step (the most expensive part)
    miss = 0.0
    q_pk = 0.0
    if ph <= 2 or (ph == 3 and alt > TRIM_ALT):
        pr = predict_impact(telem)
        miss = pr[0] - TARGET_DR
        q_pk = pr[1]
        mem["miss"] = miss
        mem["qpk"] = q_pk

    if ph == 1 and abs(miss) > RETRIM and alt > RETRIM_ALT:
        ph = 0
    if ph == 0:
        last = mem.get("last_miss", miss)
        if abs(miss) < BOOST_TOL or (miss * last < 0.0 and
                                      mem.get("burning", False)):
            ph = 1
            mem["burning"] = False
        else:
            mem["burning"] = True
            mem["last_miss"] = miss
            pitch = 0.0
            if miss > 0.0:
                pitch = 180.0
            n = engines_for(telem, G_LIM)
            thr = 1.0
            if abs(miss) < 15000.0:
                n = 1
                thr = clamp(abs(miss) / 15000.0, 0.32, 1.0)
            cmd = {"throttle": thr, "pitch_deg": pitch, "active_engines": n}
    if ph == 1 and alt < ENTRY_ALT and vz < 0.0:
        ph = 3
    if ph == 3 and alt > TRIM_ALT and q_pk > Q_ENTRY:
        ph = 2

    if ph == 2:
        if q_pk <= 0.9 * Q_ENTRY or telem["v_air_ms"] <= ENTRY_V:
            ph = 3
        else:
            # retrograde, steered: more horizontal thrust shortens the
            # impact point, more vertical thrust stretches it
            v = max(1.0, telem["v_surface_ms"])
            ux = -vx / v - clamp(miss / ENTRY_GAIN, -ENTRY_TILT, ENTRY_TILT)
            uz = -vz / v
            n = min(ENTRY_ENG, engines_for(telem, G_LIM - 3.0))
            cmd = {"throttle": 1.0, "pitch_deg": degrees(atan2(uz, ux)),
                   "active_engines": n}

    if ph == 3 and alt > TRIM_ALT and abs(miss) > TRIM_TOL:
        # trim the impact point with one engine at low throttle while the
        # prediction is still good
        pitch = 0.0
        if miss > 0.0:
            pitch = 180.0
        cmd = {"throttle": clamp(abs(miss) / 3000.0, 0.32, 1.0),
               "pitch_deg": pitch, "active_engines": 1}

    if ph == 4:
        cmd = landing_burn(telem, mem, x_err)
    mem["ph"] = ph
    return cmd


def landing_burn(telem, mem, x_err):
    alt = telem["alt_m"]
    vz = telem["v_radial_ms"]
    vx = telem["v_rel_tangential_ms"]
    g = telem["local_g_ms2"]
    mass = telem["mass_t"]
    f1 = telem["single_engine_thrust_kn"]
    a1 = f1 / mass                      # m/s^2 per engine at full throttle
    n_max = engines_for(telem, G_LIM)
    # drag acceleration (it brakes too): q * Cd * A_ref / m along -v
    v = max(telem["v_air_ms"], 1.0)
    a_d = telem["dyn_pressure_pa"] * CD \
        * clamp(6.5 + 0.045 * PROP_S1_T, 7.0, 28.0) / (mass * 1000.0)
    d_v = -a_d * vz / v
    d_h = -a_d * vx / v
    if alt > FINAL_ALT:
        # vertical: constant deceleration to TD_SPEED at FINAL_ALT
        hh = max(alt - FINAL_ALT, 0.5)
        a_v = (vz * vz - TD_SPEED * TD_SPEED) / (2.0 * hh) + g
        if vz > -TD_SPEED:
            a_v = g - 1.0
        # horizontal: zero-effort-miss / zero-effort-velocity onto the pad
        t_go = clamp(2.0 * hh / max(-vz, 1.0), 2.0, 60.0)
        a_h = -6.0 * x_err / (t_go * t_go) - 4.0 * vx / t_go
        a_h = clamp(a_h, -a_v * tan(radians(TILT_MAX)),
                    a_v * tan(radians(TILT_MAX)))
    else:
        a_v = g + (-TD_SPEED - vz) * 2.0
        a_h = -vx * 1.5
    a_v = max(a_v - d_v, 0.0)
    a_h = a_h - d_h
    a_cmd = sqrt(a_v * a_v + a_h * a_h)
    # fewest engines that give the acceleration at <= 90% throttle
    n = int(clamp(ceil(a_cmd / (0.9 * a1)), 1, n_max))
    thr = a_cmd / (a1 * n)
    if thr < 0.32:
        if thr < 0.16 and alt > FINAL_ALT and vz < -TD_SPEED:
            thr = 0.0
        else:
            thr = 0.32
    thr = clamp(thr, 0.0, 1.0)
    pitch = 90.0
    if a_cmd > 0.01:
        pitch = degrees(atan2(a_v, a_h))
    return {"throttle": thr, "pitch_deg": pitch, "active_engines": n}
