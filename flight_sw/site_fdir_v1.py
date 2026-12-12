# site_fdir_v1 - mandatory step_site() for every off-Earth compute / power / industry asset.
# Priority: SEL latch-up > debris > load shedding (flare/CME/battery) > thermal 245-335 K > cryo ullage > dust/glaze.


def step_site(telem, mem):
    cmd = {
        "enabled": True,
        "duty_cycle": 1.0,
        "heater_kw": 0.0,
        "cryocooler_kw": 0.0,
        "coolant_loop": "dual",
        "edac_scrub": telem.get("edac_seu_count", 0) > 0,
        "auto_repair": telem.get("health", 1.0) < 0.92 and telem.get("repair_parts_needed_t", 0.0) > 0.0,
    }
    if telem.get("sel_latched", False):
        cmd["avionics_power_cycle"] = True
        cmd["duty_cycle"] = 0.0
        return cmd
    if telem.get("collision_risk_pct", 0.0) > 1.2:
        cmd["evade_conjunction"] = True
    batt = telem.get("battery_pct", 1.0)
    cme_eta = telem.get("cme_eta_ticks", -1.0)
    flare = telem.get("flare_active", False) or (cme_eta >= 0.0 and cme_eta <= 2.0)
    if flare:
        cmd["duty_cycle"] = 0.15
    elif batt < 0.25:
        cmd["duty_cycle"] = 0.10
    elif batt < 0.45 and telem.get("solar_flux", 1.0) < 0.1:
        cmd["duty_cycle"] = 0.35
    t_bus = telem.get("bus_temp_k", 290.0)
    if t_bus < 248.0:
        cmd["heater_kw"] = clamp((252.0 - t_bus) * 3.5, 5.0, 90.0)
        cmd["coolant_loop"] = "stowed"
    elif t_bus > 332.0:
        if t_bus < 360.0:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.45)
        else:
            cmd["duty_cycle"] = 0.0
        cmd["coolant_loop"] = "dual"
    u = max(telem.get("lox_ullage_kpa", 0.0), telem.get("lh2_ullage_kpa", 0.0), telem.get("lch4_ullage_kpa", 0.0))
    if u > 225.0 and batt > 0.30 and t_bus < 340.0:
        cmd["cryocooler_kw"] = clamp((u - 220.0) * 1.4, 8.0, 95.0)
    if telem.get("solar_dust_coat", 0.0) > 0.12 and batt > 0.50:
        cmd["eds_dust_sweep_kw"] = 12.0
    if telem.get("auger_glaze_mm", 0.0) > 0.8 and batt > 0.50:
        cmd["bakeout_kw"] = 20.0
        cmd["drill_rpm"] = -40.0
    return cmd
