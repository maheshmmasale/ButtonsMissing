import math

# Atmospheric reentry flight software for the Space Race onboard VM
# (/docs/flight-vm, phase atmospheric_reentry). Upload as-is.
# Test locally first:
#   python3 tools/lint_vm.py --strict flight_sw/reentry.py
#   python3 tests/test_reentry_docking.py
#
# Guidance (aoa held at +30 deg = maximum C_D and full L/D; the vertical
# lift is modulated with bank, u = cos(bank) in -1..1):
#   1. drag tracking: hold the drag acceleration a_D at a reference D_REF
#      (or, with TARGET_DOWNRANGE_M > 0, at v^2 / (2 * range to go), which
#      flies a constant-deceleration range law). An outer loop turns the
#      drag error into a sink-rate command around the constant-drag
#      equilibrium hdot = -2 H a_D / v; an inner loop picks the vertical
#      lift that gives that sink rate.
#   2. g-limit: full lift-up above G_SOFT.
#   3. terminal: below V_TERMINAL, lift-up (bank 0) for maximum drag; the
#      parachutes deploy by themselves.
#   4. retro burn (only when mass_t > chute_max_mass_t and the vehicle has
#      engines): a braking curve v_goal(alt) with the 0.32 throttle floor.
#      The engines push against the air-relative velocity.

# ---- tunables (set to your HeatshieldSpec) --------------------------------
SHIELD_D_M = 4.0        # heatshield diameter_m
LD_MAX = 0.30           # heatshield lift_to_drag
AOA = 30.0              # deg, |aoa| for C_D_belly and lift
H_SCALE = 7560.0        # m, density scale height above 12 km (0.9 * 8400)
D_REF = 45.0            # m/s^2, drag reference (no downrange target)
D_MIN = 15.0            # m/s^2, range-law drag limits
D_MAX = 80.0
TARGET_DOWNRANGE_M = 0.0  # > 0: aim the drag law at this downrange_m
S_TERMINAL = 30000.0    # m flown after V_TERMINAL (subtracted from range to go)
K_DRAG = 0.04           # 1/s, drag error -> sink-rate command
K_HDOT = 0.12           # 1/s, sink-rate error -> radial acceleration
D_ACTIVE = 0.8          # m/s^2, guidance starts at this drag acceleration
G_SOFT = 11.0           # g, go full lift-up above this (RUD at 14.5 g)
V_TERMINAL = 1500.0     # m/s air speed, end of bank modulation
CHUTE_MARGIN = 0.98     # retro only if mass_t > this * chute_max_mass_t
RETRO_ALT = 4000.0      # m, arm the retro logic below this altitude
V_TOUCH = 2.5           # m/s, braking-curve speed at ALT_TOUCH
ALT_TOUCH = 3.0         # m
BRAKE_FRAC = 0.6        # fraction of (a_max - g) used by the braking curve
K_V = 0.8               # 1/s, speed error -> acceleration


def retro(telem, mem):
    """Throttle for the final retro burn (0.0 = engines off)."""
    alt = telem["alt_m"]
    mass = telem["mass_t"]
    f_max = telem["max_thrust_kn"]
    if f_max <= 0.0 or telem["stage_fuel_t"] <= 0.0 or mass <= 0.0:
        return 0.0
    if mass <= CHUTE_MARGIN * telem["chute_max_mass_t"]:
        return 0.0
    if alt > RETRO_ALT or telem["v_radial_ms"] >= 0.0:
        return 0.0
    g = telem["local_g_ms2"]
    a_max = f_max / mass                       # kN / t = m/s^2
    speed = telem["v_air_ms"]
    a_brk = BRAKE_FRAC * (a_max - g)
    if a_brk < 0.5:
        a_brk = 0.5
    v_goal = V_TOUCH + sqrt(2.0 * a_brk * max(0.0, alt - ALT_TOUCH))
    if not mem.get("burn", False):
        if speed <= v_goal:
            return 0.0
        mem["burn"] = True
    a_cmd = g + a_brk + K_V * (speed - v_goal)
    if speed < v_goal:
        a_cmd = g + K_V * (speed - v_goal)
    thr = a_cmd / a_max
    if alt < ALT_TOUCH + 2.0 and speed < V_TOUCH:
        return 0.0                              # don't hover at the floor
    if thr < 0.16:
        return 0.0
    return clamp(thr, 0.32, 1.0)


def step(telem, mem):
    v = telem["v_air_ms"]
    q = telem["dyn_pressure_pa"]
    mass = telem["mass_t"] * 1000.0
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    r = telem["r_m"]

    area = math.pi * SHIELD_D_M * SHIELD_D_M / 4.0
    cd = 1.35 + 0.95 * AOA / 30.0
    a_d = q * cd * area / mass
    u = mem.get("u", 1.0)

    if v < V_TERMINAL:
        u = 1.0
    elif a_d >= D_ACTIVE:
        d_ref = D_REF
        if TARGET_DOWNRANGE_M > 0.0:
            s_go = TARGET_DOWNRANGE_M - S_TERMINAL - telem["downrange_m"]
            d_ref = D_MAX
            if s_go > 1000.0:
                d_ref = clamp(v * v / (2.0 * s_go), D_MIN, D_MAX)
        hdot_ref = -2.0 * H_SCALE * a_d / v
        hdot_cmd = hdot_ref - K_DRAG * H_SCALE * log(d_ref / a_d)
        a_r = K_HDOT * (hdot_cmd - vr)
        # vertical non-gravitational acceleration needed (gravity minus
        # centrifugal), minus what drag already gives radially
        a_ng = a_r + telem["local_g_ms2"] - vt * vt / r
        a_lift = a_ng + a_d * vr / v
        u = clamp(a_lift / (a_d * LD_MAX), -1.0, 1.0)
    if telem["g_load"] > G_SOFT:
        u = 1.0
    mem["u"] = u

    bank = degrees(acos(clamp(u, -1.0, 1.0)))
    cmd = {"aoa_cmd_deg": AOA, "bank_deg": bank}
    thr = retro(telem, mem)
    cmd["throttle"] = thr
    return cmd
