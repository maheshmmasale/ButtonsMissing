# step_site FDIR for ORBITAL vehicles (issue #45). Upload as-is (def step_site).
#   python3 tools/lint_vm.py --strict flight_sw/site_fdir_orbital.py step_site
#
# Lost-vehicle lessons (Starter Lifter, tick 1766):
#   * no program bound: cryo ullage, a coolant-loop leak and SEUs ran unchecked;
#   * an emergency FDIR that set duty_cycle 0 starved attitude control (power
#     ratio 0.06, "unautonomous"), stopped dodging debris, and the vehicle was
#     hit in a Kessler cascade.
# So: duty_cycle NEVER goes below DUTY_FLOOR (heat is shed by heater/coolant/
# radiator settings first), evade_conjunction is ALWAYS set (no optional key),
# and every telem read has a default so the program never raises.

DUTY_FLOOR = 0.30       # never below this: attitude control + dodging stay powered
DUTY_NOMINAL = 0.50     # idle orbital vehicle, modest heat
DUTY_HOT = 0.30         # bus above T_HOT
DUTY_FLARE = 0.30       # flare / CME inbound, battery low
T_COLD = 248.0          # K, heater below this (freeze < 218 K)
T_HOT = 332.0           # K, shed load above this (runaway > 395 K)
LOOP_LEAK_KPA = 200.0   # a loop below this is leaking: isolate it
ULLAGE_COOL = 225.0     # kPa, cryocooler above this
ULLAGE_VENT = 270.0     # kPa, vent above this (relief / damage at 285)


def step_site(telem, mem):
    t_bus = telem.get("bus_temp_k", 300.0)
    batt = telem.get("battery_pct", 1.0)
    loop_a = telem.get("loop_a_kpa", 250.0)
    loop_b = telem.get("loop_b_kpa", 250.0)
    health = telem.get("health", 1.0)
    cmd = {
        "enabled": True,
        "duty_cycle": DUTY_NOMINAL,
        "heater_kw": 0.0,
        "cryocooler_kw": 0.0,
        "coolant_loop": "dual",
        "evade_conjunction": True,          # always, in orbit: never gated on a key
        "edac_scrub": telem.get("edac_seu_count", 0) > 0,
        "auto_repair": health < 0.92 and telem.get("repair_parts_needed_t", 0.0) > 0.0,
    }

    # coolant: isolate a leaking loop (hysteresis-free: lower pressure loses)
    if loop_a < LOOP_LEAK_KPA and loop_b >= loop_a:
        cmd["coolant_loop"] = "loop_b"
    elif loop_b < LOOP_LEAK_KPA and loop_a > loop_b:
        cmd["coolant_loop"] = "loop_a"

    # radiation latch-up: power-cycle the avionics, KEEP the floor
    if telem.get("sel_latched", False):
        cmd["avionics_power_cycle"] = True

    # space weather / battery: shed load, but not below the floor
    cme_eta = telem.get("cme_eta_ticks", -1.0)
    if telem.get("flare_active", False) or (cme_eta >= 0.0 and cme_eta <= 2.0):
        cmd["duty_cycle"] = DUTY_FLARE
    elif batt < 0.25:
        cmd["duty_cycle"] = DUTY_FLARE

    # thermal: heater when cold; when hot, shed through duty then the loop
    if t_bus < T_COLD:
        cmd["heater_kw"] = clamp((T_COLD + 4.0 - t_bus) * 3.5, 5.0, 90.0)
        cmd["coolant_loop"] = "stowed"      # keep heat in
    elif t_bus > T_HOT:
        cmd["duty_cycle"] = min(cmd["duty_cycle"], DUTY_HOT)
        if cmd["coolant_loop"] == "stowed":
            cmd["coolant_loop"] = "dual"

    # cryo ullage: cool when there is power and thermal room, vent before 285 kPa
    lox_u = telem.get("lox_ullage_kpa", 0.0)
    lh2_u = telem.get("lh2_ullage_kpa", 0.0)
    lch4_u = telem.get("lch4_ullage_kpa", 0.0)
    max_u = max(lox_u, max(lh2_u, lch4_u))
    if max_u > ULLAGE_COOL and batt > 0.30 and t_bus < 330.0:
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

    cmd["duty_cycle"] = max(DUTY_FLOOR, cmd["duty_cycle"])
    return cmd
