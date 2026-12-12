# step_site FDIR for a PAYLOAD assembly deployed in LEO (compute station or dual-solar
# power station; issue #107 gate 5b). Upload as-is (def step_site).
#   python3 tools/lint_vm.py --strict flight_sw/site_payload_leo.py step_site
#
# Flight 1 lost its lifter battery 60 -> 0 kWh in 2 ticks (4 kW base draw x 8.64 h = 34.6
# kWh/tick with the array dark). So: the load follows the POWER BUDGET (generation +
# what the battery can give while staying above BATTERY_RESERVE), duty_cycle never goes
# below DUTY_FLOOR (avionics + attitude control + dodging stay powered), evade_conjunction
# is always set, the bus is held inside 238..335 K for the compute cluster, and every telem
# read has a default so the program never raises.

# ---- config (edit per payload) -------------------------------------------------------
DUTY_FLOOR = 0.10         # never below: avionics, attitude control, dodging
                          # (0.10 x a 180 kW cluster = 18 kW; the stand must confirm it keeps
                          # the vehicle 'autonomous/powered'; raise if it does not)
BATTERY_RESERVE = 0.35    # keep battery_pct at or above this through darkness
HORIZON_TICKS = 3.0       # spread the usable battery over this many ticks
TICK_H = 8.64             # hours per tick
RECIPE = ""               # "" = leave the policy's recipe alone (compute runs by duty)
BEAM_TARGET_NODE = ""     # power beamer: node id to beam to ("" = no beaming change)
T_COLD = 240.0            # K, heater below this (battery derates < 238 K)
T_SOFT = 320.0            # K, start shedding load above this
T_HOT = 335.0             # K, compute derates above this
T_CRIT = 350.0            # K, minimum duty at or above this
LOOP_LEAK_KPA = 200.0
ULLAGE_COOL = 225.0
ULLAGE_VENT = 270.0


def step_site(telem, mem):
    t_bus = telem.get("bus_temp_k", 300.0)
    cap = telem.get("battery_cap_kwh", 0.0)
    batt_kwh = telem.get("battery_kwh", 0.0)
    batt = telem.get("battery_pct", 1.0)
    if cap > 0.0:
        batt = batt_kwh / cap                       # exact when the capacity is known
    gen = telem.get("solar_gen_kw", 0.0) + telem.get("nuclear_gen_kw", 0.0)
    base = telem.get("base_draw_kw", 4.0)
    full = telem.get("full_duty_draw_kw", base + 1.0)
    span = max(1.0, full - base)
    loop_a = telem.get("loop_a_kpa", 250.0)
    loop_b = telem.get("loop_b_kpa", 250.0)
    health = telem.get("health", 1.0)

    # ---- power budget -> duty ------------------------------------------------------
    usable_kwh = 0.0
    if cap > 0.0:
        usable_kwh = max(0.0, batt_kwh - BATTERY_RESERVE * cap)
    budget_kw = gen                                 # sunlit: live on generation, recharge
    if gen < base + DUTY_FLOOR * span:              # cannot even hold the floor from the array:
        budget_kw = gen + usable_kwh / (TICK_H * HORIZON_TICKS)   # draw the battery, above reserve
    duty = (budget_kw - base) / span
    if batt < BATTERY_RESERVE:
        duty = min(duty, DUTY_FLOOR)                # below reserve: floor until recharged
    if telem.get("last_power_ratio", 1.0) < 0.9:
        duty = min(duty, 0.5 * telem.get("duty_cycle", 1.0), DUTY_FLOOR + 0.2)
    cme_eta = telem.get("cme_eta_ticks", -1.0)
    if telem.get("flare_active", False) or (cme_eta >= 0.0 and cme_eta <= 2.0):
        duty = min(duty, DUTY_FLOOR)
    # ---- thermal: radiator/coolant first, then duty -----------------------------------
    cmd = {
        "enabled": True,
        "heater_kw": 0.0,
        "cryocooler_kw": 0.0,
        "coolant_loop": "dual",
        "evade_conjunction": True,                  # always: never gated on a key
        "edac_scrub": telem.get("edac_seu_count", 0) > 0,
        "auto_repair": health < 0.92 and telem.get("repair_parts_needed_t", 0.0) > 0.0,
    }
    if loop_a < LOOP_LEAK_KPA and loop_b >= loop_a:
        cmd["coolant_loop"] = "loop_b"
    elif loop_b < LOOP_LEAK_KPA and loop_a > loop_b:
        cmd["coolant_loop"] = "loop_a"
    if t_bus < T_COLD:
        cmd["heater_kw"] = clamp((T_COLD + 6.0 - t_bus) * 3.5, 5.0, 90.0)
        cmd["coolant_loop"] = "stowed"
        duty = min(duty, 0.5)                       # cold derate: light load only
    elif t_bus > T_SOFT:
        scale = clamp((T_CRIT - t_bus) / (T_CRIT - T_SOFT), 0.0, 1.0)
        duty = min(duty, DUTY_FLOOR + (1.0 - DUTY_FLOOR) * scale)

    if telem.get("sel_latched", False):
        cmd["avionics_power_cycle"] = True
    # ---- cryo ----------------------------------------------------------------------------
    lox_u = telem.get("lox_ullage_kpa", 0.0)
    lh2_u = telem.get("lh2_ullage_kpa", 0.0)
    lch4_u = telem.get("lch4_ullage_kpa", 0.0)
    max_u = max(lox_u, max(lh2_u, lch4_u))
    if max_u > ULLAGE_COOL and batt > 0.30 and t_bus < T_HOT:
        cmd["cryocooler_kw"] = clamp((max_u - 220.0) * 1.4, 8.0, 95.0)
    if max_u > ULLAGE_VENT:
        vent = {}
        if lh2_u > ULLAGE_VENT:
            vent["lh2"] = 0.2
        if lox_u > ULLAGE_VENT:
            vent["lox"] = 0.5
        if lch4_u > ULLAGE_VENT:
            vent["lch4"] = 0.3
        cmd["vent"] = vent
    # ---- revenue policy ----------------------------------------------------------------
    if RECIPE != "":
        cmd["recipe"] = RECIPE
    if BEAM_TARGET_NODE != "":
        cmd["power_beam_target_node"] = BEAM_TARGET_NODE
    cmd["duty_cycle"] = clamp(duty, DUTY_FLOOR, 1.0)
    return cmd
