import math

# booster_landing_v0 - DRAFT (not yet swept on a local landing twin). Explicit retrograde (no default!),
# suicide-burn timing from raw kinematics, explicit near-vertical touchdown. Target touchdown <= 3.5 m/s.

def step(telem, mem):
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    vt = telem["v_rel_tangential_ms"]
    g = telem["local_g_ms2"]
    m = max(1.0, telem["mass_t"] * 1000.0)
    amax = telem["max_thrust_kn"] * 1000.0 / m
    speed = sqrt(vr * vr + vt * vt)
    retro = degrees(atan2(-vr, -vt))
    # boostback / entry: hold retrograde, engines off until the braking distance approaches altitude
    a_net = max(0.5, amax * 0.85 - g)
    stop_dist = speed * speed / (2.0 * a_net)
    if mem.get("burn", 0) == 0 and alt > stop_dist * 1.15 + 150.0:
        return {"throttle": 0.0, "pitch_deg": retro}
    mem["burn"] = 1
    if alt < 60.0:
        # terminal: hold descent rate ~ -2 m/s, vertical attitude
        a_cmd = g + (-2.0 - vr) * 1.5
        thr = clamp(a_cmd / max(0.1, amax), 0.32, 1.0)
        if alt < 2.0 and abs(vr) < 1.0:
            thr = 0.0
        return {"throttle": thr, "pitch_deg": 90.0}
    need = speed * speed / (2.0 * max(1.0, alt)) + g
    thr = clamp(need / max(0.1, amax), 0.32, 1.0)
    return {"throttle": thr, "pitch_deg": retro}
