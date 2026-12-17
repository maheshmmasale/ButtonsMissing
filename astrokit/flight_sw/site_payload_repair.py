# step_site FDIR for a PAYLOAD assembly deployed in LEO (compute station or dual-solar
# power station; issue #107 gate 5b). Upload as-is (def step_site).
#   python3 tools/lint_vm.py --strict flight_sw/site_payload_leo.py step_site
#
# Flight 1 lost its lifter battery 60 -> 0 kWh in 2 ticks (4 kW base draw x 8.64 h = 34.6
# kWh/tick with the array dark). Stand results for v1 (654d0b172c2d): orbital_conjunction and
# cme_storm ok; high_heat survived but the duty cycled 0.1 <-> 1.0 (bus 300 -> 400 K in one
# tick, 36 overheat ticks); lunar_night died (battery 0 after 12 ticks at duty 0.1 = 87 kWh/
# tick, then the heater had no power and the bus froze to 100 K).
# Priority: NO FREEZE > NO ZERO POWER > revenue. So:
#   * thermal duty cap is a feedback loop on bus_temp_k (mem["dcap"]): cut fast above
#     T_TARGET, creep up below it, hard floor above T_HARD. No bang-bang.
#   * in a LONG DARK (ticks_to_lighting_change >= DEEP_DARK_TICKS, or dark for DARK_TICKS_SEEN
#     ticks) the battery is spread over the whole night (down to NIGHT_RESERVE, never 0):
#     heater first (hold the bus above T_HOLD, coolant stowed to keep the heat), the rest is
#     duty, which may go as low as DUTY_MIN_NIGHT (> 0) -- DUTY_FLOOR is for short eclipses.
#   * evade_conjunction always; every telem read has a default (never raises).

# ---- config (edit per payload) -------------------------------------------------------
DUTY_FLOOR = 0.10         # short eclipses / thermal: never below (avionics, attitude, dodging)
DUTY_MIN_NIGHT = 0.005    # deep night: lowest duty, still > 0
BATTERY_RESERVE = 0.35    # keep battery_pct at or above this through SHORT darkness
NIGHT_RESERVE = 0.05      # deep night: never plan below this fraction of capacity
HORIZON_TICKS = 8.0       # short eclipse: spread usable battery over this many ticks
DEEP_DARK_TICKS = 8.0     # ticks_to_lighting_change at or above this = long night
DARK_TICKS_SEEN = 2       # ...or this many consecutive dark ticks observed
DARK_DEFAULT_TICKS = 66.0 # night length when ticks_to_lighting_change is missing (lunar night)
TICK_H = 8.64             # hours per tick
RECIPE = ""               # "" = leave the policy's recipe alone (compute runs by duty)
BEAM_TARGET_NODE = ""     # power beamer: node id to beam to ("" = no beaming change)
T_COLD = 240.0            # K, heater below this (battery derates < 238 K, freeze 218 K)
T_HOLD = 245.0            # K, deep night: hold the bus at or above this
HEATER_NIGHT_MAX = 3.0    # kW, deep-night heater ceiling (energy is the constraint)
T_TARGET = 322.0          # K, thermal duty loop setpoint (compute derates above 335 K)
T_HARD = 345.0            # K, at or above: duty at the floor
K_DOWN = 0.012            # duty per K to cut when above T_TARGET
K_UP = 0.004              # duty per K to add when below T_TARGET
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

    # ---- dark bookkeeping ---------------------------------------------------------------
    dark = gen < base + DUTY_FLOOR * span
    ttl = telem.get("ticks_to_lighting_change", -1.0)
    n_dark = 0
    if dark:
        n_dark = mem.get("n_dark", 0) + 1
    mem["n_dark"] = n_dark
    deep = dark and (ttl >= DEEP_DARK_TICKS or n_dark >= DARK_TICKS_SEEN)

    cmd = {
        "enabled": True,
        "heater_kw": 0.0,
        "cryocooler_kw": 0.0,
        "coolant_loop": "dual",
        "evade_conjunction": True,                  # always: never gated on a key
        "edac_scrub": telem.get("edac_seu_count", 0) > 0,
        "auto_repair": health < 0.95,   # #125: maintenance wear, always repair (parts flown as cargo)
    }
    if loop_a < LOOP_LEAK_KPA and loop_b >= loop_a:
        cmd["coolant_loop"] = "loop_b"
    elif loop_b < LOOP_LEAK_KPA and loop_a > loop_b:
        cmd["coolant_loop"] = "loop_a"

    # ---- thermal duty cap: feedback on the bus, no bang-bang ---------------------------------
    dcap = mem.get("dcap", 1.0)
    if t_bus > T_TARGET:
        dcap = dcap - K_DOWN * (t_bus - T_TARGET)
    else:
        dcap = dcap + K_UP * (T_TARGET - t_bus)
    if t_bus >= T_HARD:
        dcap = DUTY_FLOOR
    dcap = clamp(dcap, DUTY_FLOOR, 1.0)
    mem["dcap"] = dcap

    # ---- power budget -> duty ----------------------------------------------------------------
    heater = 0.0
    duty_min = DUTY_FLOOR
    if deep:
        # long night: spread the battery over the whole night; heater first, duty gets the rest
        duty_min = DUTY_MIN_NIGHT
        nights = max(2.0, DARK_DEFAULT_TICKS - n_dark)    # ticks left if the length is unknown
        if ttl > 0.0:
            nights = ttl
        usable = 0.0
        if cap > 0.0:
            usable = max(0.0, batt_kwh - NIGHT_RESERVE * cap)
        budget_kw = usable / (TICK_H * (nights + 2.0))   # +2 ticks margin
        if t_bus < T_HOLD:
            heater = clamp((T_HOLD + 4.0 - t_bus) * 0.6, 0.0, min(HEATER_NIGHT_MAX, budget_kw))
        cmd["heater_kw"] = heater
        if t_bus < 290.0:
            cmd["coolant_loop"] = "stowed"          # keep the heat in
        duty = (budget_kw - base - heater) / span
    else:
        usable_kwh = 0.0
        if cap > 0.0:
            usable_kwh = max(0.0, batt_kwh - BATTERY_RESERVE * cap)
        budget_kw = gen                             # sunlit: live on generation, recharge
        if dark:                                    # short eclipse: battery above the reserve
            budget_kw = gen + usable_kwh / (TICK_H * HORIZON_TICKS)
        duty = (budget_kw - base) / span
        if batt < BATTERY_RESERVE:
            duty = min(duty, DUTY_FLOOR)
        if t_bus < T_COLD:
            cmd["heater_kw"] = clamp((T_COLD + 6.0 - t_bus) * 3.5, 5.0, 90.0)
            cmd["coolant_loop"] = "stowed"
            duty = min(duty, 0.5)
    if telem.get("last_power_ratio", 1.0) < 0.9:
        duty = min(duty, DUTY_FLOOR + 0.2)
    cme_eta = telem.get("cme_eta_ticks", -1.0)
    if telem.get("flare_active", False) or (cme_eta >= 0.0 and cme_eta <= 2.0):
        duty = min(duty, DUTY_FLOOR)
    duty = min(duty, dcap)

    if telem.get("sel_latched", False):
        cmd["avionics_power_cycle"] = True
    # ---- cryo ----------------------------------------------------------------------------
    lox_u = telem.get("lox_ullage_kpa", 0.0)
    lh2_u = telem.get("lh2_ullage_kpa", 0.0)
    lch4_u = telem.get("lch4_ullage_kpa", 0.0)
    max_u = max(lox_u, max(lh2_u, lch4_u))
    if max_u > ULLAGE_COOL and batt > 0.30 and t_bus < 335.0 and not deep:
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
    cmd["duty_cycle"] = clamp(duty, duty_min, 1.0)
    return cmd
