import math

# Orbital docking flight software for the Space Race onboard VM
# (/docs/flight-vm, phase orbital_docking). Upload as-is.
# Test locally first:
#   python3 tools/lint_vm.py --strict flight_sw/docking.py
#   python3 tests/test_reentry_docking.py
#
# Hill frame: x radial (R-bar), y along-track (V-bar), target at the origin.
# Capture: range <= 2.2 m, speed <= 0.45 m/s, cone_angle_deg <= 18 measured
# from -V-bar, i.e. arrive from behind the target (y < 0) with x ~ 0.
#
# Guidance:
#   * Clohessy-Wiltshire feed-forward from mean_motion_rad_s cancels the
#     3 n^2 x + 2 n v_y and -2 n v_x terms, so each axis is a double
#     integrator.
#   * x: PD to x = 0 (stay on V-bar).
#   * y, "align" mode: off the approach corridor, go to (or back off to) a
#     hold point on -V-bar far enough out to be inside GATE_IN. Starting
#     ahead of (or level with) the target, first step out to AVOID_X on
#     R-bar so the move to -V-bar passes the target at a safe distance.
#   * y, "approach" mode: closing-speed schedule
#     v_ref = clamp(V_MIN + K_R * (range - R_CAPTURE), V_MIN, V_MAX).
#     Falls back to "align" if the cone angle exceeds GATE_OUT.

# ---- tunables ----------------------------------------------------------
V_MAX = 1.5             # m/s, closing speed far out
V_MIN = 0.12            # m/s, closing speed at contact (limit 0.45)
K_R = 0.012             # 1/s, closing-speed schedule slope
R_CAPTURE = 1.5         # m, range where the schedule reaches V_MIN
GATE_IN = 8.0           # deg, start the approach inside this cone
GATE_OUT = 14.0         # deg, abort to align outside this cone (limit 18)
HOLD_MIN = 15.0         # m, closest hold point on -V-bar
K_HOLD = 0.01           # 1/s, hold-point position gain
AVOID_X = 20.0          # m, radial detour when the target is behind us
W_X = 0.06              # rad/s, x-axis PD bandwidth
ZETA_X = 1.0            # x-axis damping ratio
K_VY = 0.12             # 1/s, along-track speed loop gain


def step(telem, mem):
    x = telem["rel_x_m"]
    y = telem["rel_y_m"]
    vx = telem["rel_vx_ms"]
    vy = telem["rel_vy_ms"]
    rng = telem["range_m"]
    n = telem["mean_motion_rad_s"]
    a_max = telem["max_rcs_accel_ms2"]
    if a_max <= 0.0 or telem["rcs_fuel_t"] <= 0.0:
        return {"thrust_x": 0.0, "thrust_y": 0.0}

    tan_in = math.tan(radians(GATE_IN))
    mode = mem.get("mode", "align")
    if mode == "align" and y < 0.0 and abs(x) <= tan_in * (-y):
        mode = "approach"
    elif mode == "approach" and (y >= 0.0 or telem["cone_angle_deg"] > GATE_OUT):
        mode = "align"
    mem["mode"] = mode

    # detour: radial offset first while not yet behind the target
    x_tgt = 0.0
    detour = mode == "align" and y > -HOLD_MIN
    if detour:
        x_tgt = AVOID_X
        if x < 0.0:
            x_tgt = -AVOID_X

    # x: CW feed-forward + PD to the V-bar (or the detour offset)
    ax = -(3.0 * n * n * x + 2.0 * n * vy) - W_X * W_X * (x - x_tgt) \
        - 2.0 * ZETA_X * W_X * vx

    # y: closing-speed schedule or hold point
    if mode == "approach":
        vy_des = clamp(V_MIN + K_R * (rng - R_CAPTURE), V_MIN, V_MAX)
    else:
        y_hold = -max(HOLD_MIN, abs(x) / tan_in + 5.0)
        vy_des = clamp(K_HOLD * (y_hold - y), -V_MAX, V_MAX)
        if detour and abs(x) < 0.7 * AVOID_X:
            vy_des = 0.0                # wait for the radial offset
    ay = 2.0 * n * vx + K_VY * (vy_des - vy)

    return {"thrust_x": clamp(ax / a_max, -1.0, 1.0),
            "thrust_y": clamp(ay / a_max, -1.0, 1.0)}
