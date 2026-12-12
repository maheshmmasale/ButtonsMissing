import math

# ascent_v1 - ButtonsMissing. Starter Lifter Mk-I (methalox S1 / hydrolox S2).
# - altitude-scheduled pitch program, bounded by an AoA limiter that keeps q*sin(AoA) <= 18% of max-Q
#   (server RUD threshold is 30%), so headwinds/shear cannot flatten or break the trajectory
# - Max-Q throttle bucket (target 55% of limit)
# - S1 separation at reserve, fairing jettison above the atmosphere (avoids the 14 kPa trap)
# - S2 vertical-velocity-hold insertion toward H_INSERT
# - EXPLICIT SECO from raw vis-viva apsides (server has no auto-SECO)

KICK_ALT = 800.0
PITCH_END = 22.0
ALT_END = 60000.0
EXPO = 0.55
Q_BUCKET = 0.55
AOA_FRAC = 0.18
S1_RESERVE_T = 0.5
H_INSERT = 200000.0
TAU = 40.0
PERI_SECO = 160000.0
FAIRING_ALT = 115000.0


def apsides(telem):
    r = telem["r_m"]
    rb = telem["body_radius_m"]
    mu = telem["body_mu_m3_s2"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    en = 0.5 * (vr * vr + vt * vt) - mu / r
    h = r * vt
    d = 1.0 + 2.0 * en * h * h / (mu * mu)
    ecc = sqrt(d) if d > 0.0 else 0.0
    if en >= -1e-6:
        return [1e12, r - rb, ecc]
    a = -mu / (2.0 * en)
    return [a * (1.0 + ecc) - rb, a * (1.0 - ecc) - rb, ecc]


def aoa_limit(pitch, telem):
    q = telem["dyn_pressure_pa"]
    if q < 3000.0:
        return pitch
    vr = telem["v_radial_ms"]
    vrel = telem["v_rel_tangential_ms"]
    fpa = degrees(atan2(vr, max(1.0, vrel)))
    lim = degrees(asin(clamp(AOA_FRAC * telem["max_q_limit_pa"] / q, 0.0, 1.0)))
    return clamp(pitch, fpa - lim, fpa + lim)


def step(telem, mem):
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    q = telem["dyn_pressure_pa"]
    qmax = telem["max_q_limit_pa"]
    ap = apsides(telem)
    if mem.get("seco", 0) == 1 or (ap[1] >= PERI_SECO and ap[2] < 0.2):
        mem["seco"] = 1
        return {"throttle": 0.0, "pitch_deg": 0.0}

    cmd = {"throttle": 1.0, "pitch_deg": 90.0, "stage_sep": False, "fairing_jettison": False}

    if telem["stage_idx"] == 0:
        if alt < KICK_ALT:
            pitch = 90.0
        else:
            f = clamp((alt - KICK_ALT) / ALT_END, 0.0, 1.0)
            pitch = 90.0 - (90.0 - PITCH_END) * (f ** EXPO)
        cmd["pitch_deg"] = clamp(aoa_limit(pitch, telem), 0.0, 90.0)
        if q > Q_BUCKET * qmax:
            cmd["throttle"] = clamp(1.0 - (q - Q_BUCKET * qmax) / (0.15 * qmax), 0.32, 1.0)
        if telem["stage_fuel_t"] <= S1_RESERVE_T:
            cmd["stage_sep"] = True
        return cmd

    if telem["fairing_attached"] and alt > FAIRING_ALT:
        cmd["fairing_jettison"] = True
    r = telem["r_m"]
    mu = telem["body_mu_m3_s2"]
    acc = telem["max_thrust_kn"] * 1000.0 / max(1.0, telem["mass_t"] * 1000.0)
    g_eff = mu / (r * r) - vt * vt / r
    vr_des = clamp((H_INSERT - alt) / TAU, -120.0, 500.0)
    a_r = g_eff + (vr_des - vr) / 15.0
    s = clamp(a_r / max(0.1, acc), -0.8, 0.95)
    cmd["pitch_deg"] = clamp(aoa_limit(degrees(asin(s)), telem), -40.0, 75.0)
    return cmd
