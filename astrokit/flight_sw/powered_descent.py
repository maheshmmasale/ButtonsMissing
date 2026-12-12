import math

# Powered-descent flight software for the Space Race onboard VM
# (/docs/flight-vm, phase powered_descent). Upload as the flight stand
# `script` with phase powered_descent. Test locally first:
#   python3 tools/lint_vm.py --strict flight_sw/powered_descent.py
#   python3 tests/test_landing.py
#
# Guidance:
#   1. braking: kill the horizontal speed with most of the thrust while a
#      zero-effort-miss/velocity law flies the vertical channel down to a
#      high gate (GATE_ALT, GATE_VZ) by the time the horizontal speed is gone
#   2. terminal descent: vertical-speed profile -(TD + sqrt(2 a h)) tracked
#      with a proportional law, horizontal speed nulled
#   3. below 800 m on steep ground (terrain_slope_deg > SLOPE_OK) divert
#      sideways (divert_cmd_ms) while sinking slowly, stop the divert well
#      above the ground so no lateral speed is left at touchdown
#   4. microgravity bodies (g0 < 0.05): anchor_grapple on below 40 m
# The 0.32 throttle floor: with too much thrust for a hover the throttle
# pulses between 0 and 0.32 (fine on small bodies, where a 0.5 s pulse is a
# fraction of a m/s). pitch_deg: +90 up, 0 prograde, 180 retrograde.

# ---- tunables ----------------------------------------------------------
BRAKE_FRAC = 0.85       # fraction of full thrust used while braking
GATE_ALT = 500.0        # m, high gate at the end of braking
GATE_VZ = -10.0         # m/s vertical speed at the gate
VH_TERM = 4.0           # m/s horizontal speed that ends braking
T_TERM = 4.0            # s, braking ends when its time-to-go drops below
A_DESC = 0.6            # m/s^2 deceleration built into the terminal profile
VZ_MAX = 40.0           # m/s cap on the terminal sink rate
K_V = 1.2               # 1/s vertical-speed gain
K_H = 0.6               # 1/s horizontal-speed gain
TD_SPEED = 1.5          # m/s touchdown sink rate (capped by the body limit)
FINAL_ALT = 6.0         # m, below this: constant TD_SPEED sink
DIVERT_ALT = 800.0      # m, divert works below this (docs)
DIVERT_STOP = 80.0      # m, stop diverting below this
DIVERT_MS = 10.0        # m/s divert speed (0..12)
SLOPE_OK = 20.0         # deg, divert when the slope is steeper than this
SLOPE_GOAL = 15.0       # deg, keep diverting until the slope is this flat
VZ_DIVERT = 5.0         # m/s max sink rate while diverting
ANCHOR_ALT = 38.0       # m, grapple below this on microgravity bodies


def gate_accel(alt, vz, vh, g_eff, t):
    # [vertical, horizontal] thrust acceleration that brings (alt, vz) to
    # (GATE_ALT, GATE_VZ) and vh to 0 in t seconds
    zem = GATE_ALT - alt - vz * t
    zev = GATE_VZ - vz
    return [6.0 * zem / (t * t) - 2.0 * zev / t + g_eff, -vh / t]


def step(telem, mem):
    alt = telem["alt_m"]
    vz = telem["v_radial_ms"]
    vh = telem["v_rel_tangential_ms"]
    vt = telem["v_tangential_ms"]
    r = telem["r_m"]
    g = telem["local_g_ms2"]
    mass = telem["mass_t"]
    a1 = telem["single_engine_thrust_kn"] / mass     # m/s^2 per engine
    n_all = telem["engine_count"]
    g_eff = g - vt * vt / r          # gravity less the centrifugal term
    micro = telem["body_g_ms2"] < 0.05
    td = min(TD_SPEED, 0.4 * telem["max_touchdown_speed_ms"])
    ph = mem.get("ph", 0)
    div = 0.0

    if ph == 0:
        # time-to-go such that the energy-optimal (ZEM/ZEV) acceleration to
        # the gate needs BRAKE_FRAC of full thrust, by bisection
        a_cap = BRAKE_FRAC * a1 * n_all
        lo = 1.0
        hi = 3000.0
        k = 0
        while k < 16:
            t_go = 0.5 * (lo + hi)
            acc = gate_accel(alt, vz, vh, g_eff, t_go)
            if acc[0] * acc[0] + acc[1] * acc[1] > a_cap * a_cap:
                lo = t_go
            else:
                hi = t_go
            k += 1
        t_go = hi
        mem["t_go"] = t_go
        if t_go < T_TERM or (abs(vh) < VH_TERM and alt < 2.0 * GATE_ALT):
            ph = 1
        acc = gate_accel(alt, vz, vh, g_eff, t_go)
        a_v = clamp(acc[0], 0.0, a1 * n_all)
        a_h = acc[1]
    else:
        # ---- divert (below 800 m on steep ground) ---------------------
        if DIVERT_STOP < alt < DIVERT_ALT and \
                telem["terrain_slope_deg"] > SLOPE_GOAL and \
                (mem.get("div", False) or
                 telem["terrain_slope_deg"] > SLOPE_OK):
            div = DIVERT_MS
        mem["div"] = div > 0.0
        # ---- terminal vertical-speed profile --------------------------
        vz_ref = -min(VZ_MAX, td + sqrt(2.0 * A_DESC * max(alt - FINAL_ALT,
                                                         0.0)))
        if div > 0.0:
            vz_ref = max(vz_ref, -VZ_DIVERT)
        a_v = g_eff + (vz_ref - vz) * K_V
        a_h = -vh * K_H
        a_v = max(a_v, 0.0)
    mem["ph"] = ph

    a_cmd = sqrt(a_v * a_v + a_h * a_h)
    n = int(clamp(ceil(a_cmd / (0.9 * a1)), 1, n_all))
    thr = a_cmd / (a1 * n)
    if thr < 0.32:
        thr = 0.32 if thr >= 0.16 else 0.0
    thr = clamp(thr, 0.0, 1.0)
    pitch = 90.0
    if a_cmd > 1.0e-6:
        pitch = degrees(atan2(a_v, a_h))
    cmd = {"throttle": thr, "pitch_deg": pitch, "active_engines": n}
    if ph == 1:
        cmd["divert_cmd_ms"] = div
    if micro and alt < ANCHOR_ALT:
        cmd["anchor_grapple"] = True
    return cmd
