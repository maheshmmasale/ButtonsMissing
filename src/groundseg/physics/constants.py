AU_KM = 149_597_870.7
LIGHT_SPEED_KMS = 299_792.458
G0 = 9.80665
MU_SUN = 1.32712440018e11          # km^3/s^2
MU = {"sun": 1.32712440018e11, "earth": 398_600.4418, "moon": 4_904.8695, "mars": 42_828.37, "jupiter": 126_686_534.0}
SIM_HOURS_PER_TICK = 8.64
SECONDS_PER_TICK = 31_104.0
V_EQ_EARTH = 465.1                  # m/s

# body: g0, R_km, temp0, rho0, H_scale, atm_top_km, k_SG, parking_alt_km, min_safe_peri_km, v_circ
BODIES = {
    "earth": dict(g0=9.80665, R_km=6371.0, temp0=288.0, rho0=1.225, H=8400.0, atm_top_km=110.0, k_sg=1.7415e-4,
                  gamma_r=401.8, p0=101_325.0, parking_km=220.0, min_peri_km=145.0),
    "moon": dict(g0=1.625, R_km=1737.4, temp0=210.0, rho0=0.0, H=1.0, atm_top_km=0.0, k_sg=0.0, gamma_r=0.0,
                 p0=0.0, parking_km=100.0, min_peri_km=45.0),
    "mars": dict(g0=3.721, R_km=3389.5, temp0=215.0, rho0=0.020, H=11100.0, atm_top_km=115.0, k_sg=1.90e-4,
                 gamma_r=250.0, p0=610.0, parking_km=250.0, min_peri_km=150.0),
}

# propellant: base vac isp, tank mass frac, lox frac
PROPELLANTS = {
    "kerolox": (342.0, 0.042, 0.720), "methalox": (378.0, 0.048, 0.780), "hydrolox": (455.0, 0.075, 0.857),
    "lh2_ntp": (880.0, 0.115, 0.0), "xenon_hall": (2900.0, 0.110, 0.0),
}

EARTH_SHELLS = {  # node: (alt_km, a_km, inc_deg)
    "leo_equatorial": (400, 6778, 2.5), "leo_return": (400, 6778, 51.64), "leo_freeflyer": (560, 6938, 28.5),
    "sso_polar": (620, 6998, 97.6), "meo_ring": (20200, 26578, 55.0), "geo_ring": (35786, 42164, 0.2),
}
