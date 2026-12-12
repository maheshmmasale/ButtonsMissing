"""Physical constants. Units: km, s, kg, N (ground library) unless the name
says otherwise (_M = metres, _MS = m/s).

Values are the Space Race sim's, from /docs/physics ("every constant ...
matches crates/sim-core verbatim"). Where the sim differs from the real
world (Earth radius, no J2) the real value is kept under a *_REAL name.
"""
import math

# ---- time -----------------------------------------------------------------
SIM_HOURS_PER_TICK = 8.64
TICK_S = SIM_HOURS_PER_TICK * 3600.0          # 31,104 s
MATCH_TICKS = 10080

# ---- gravitational parameters, km^3/s^2 ------------------------------------
MU_SUN = 1.32712440018e11
MU_EARTH = 398600.4418
MU_MOON = 4904.8695
MU_MARS = 42828.37
MU_JUPITER = 126686534.0

AU_KM = 149597870.7
LIGHT_SPEED_KMS = 299792.458

# ---- Earth ------------------------------------------------------------------
R_EARTH = 6371.0              # km, the sim's (mean) radius
R_EARTH_REAL = 6378.137       # km, WGS-84 equatorial (not used by the sim)
J2_EARTH = 0.0                # the sim has no J2 term
J2_EARTH_REAL = 1.08262668e-3
# Sidereal rate. The sim's rotational assist uses a fixed 465.1 m/s at the
# equator (V_ROT_EQ_MS) rather than OMEGA_EARTH * R_EARTH (= 464.6 m/s).
OMEGA_EARTH = 2.0 * math.pi / (23.93447 * 3600.0)   # rad/s
V_ROT_EQ_MS = 465.1           # m/s, v_rot = 465.1 * cos(lat) * sin(az)
# VERIFIED (issue #4, live catalog): the sim rotates Earth at the SIDEREAL rate,
# 360 / 23.93447 h = 129.955 deg/tick. For every earth_* spaceport the catalog's
# state_vector.true_anomaly_deg at tick 34 equals 34 * 129.955 deg (mod 360)
# + lon_deg to 3 decimals (kourou: 98.464 - 52.768 = 45.696). The docs' "129.6
# deg/tick" (a 24 h day) is wrong; with it the phase would be off by 12 deg
# after 34 ticks.
EARTH_DEG_PER_TICK = 360.0 / 23.93447 * SIM_HOURS_PER_TICK

R_MOON = 1737.4               # km

G0 = 9.80665                  # m/s^2, for Isp conversions

# ---- Earth atmosphere (full sim model is in astrokit.flight2d) ---------------
RHO0 = 1.225                  # kg/m^3
SCALE_HEIGHT = 8.4            # km (H_scale = 8,400 m)
ATM_TOP_KM = 110.0

# ---- Planetary table (/docs/physics "Planetary Constants Table") -------------
# g0 m/s^2, radius km, rot_vel m/s (Earth: 465.1*cos(lat)), temp0 K,
# rho0 kg/m^3, H_scale m, atm_top km, k_SG, parking_alt km, min_safe_peri km,
# v_circ m/s, gamma_R (speed of sound a = sqrt(gamma_R * T); airless 300 m/s),
# mu km^3/s^2 (derived from g0 * R^2 where the docs give none).
BODIES = {
    "earth": dict(g0=9.80665, radius_km=6371.0, rot_vel_ms=465.1, temp0_k=288.0,
                  rho0=1.225, h_scale_m=8400.0, atm_top_km=110.0,
                  k_sg=1.7415e-4, parking_alt_km=220.0, min_safe_peri_km=145.0,
                  v_circ_ms=7772.5, gamma_r=401.8, mu=MU_EARTH),
    "moon": dict(g0=1.625, radius_km=1737.4, rot_vel_ms=4.62, temp0_k=210.0,
                 rho0=0.0, h_scale_m=None, atm_top_km=0.0, k_sg=0.0,
                 parking_alt_km=100.0, min_safe_peri_km=45.0, v_circ_ms=1634.0,
                 gamma_r=None, mu=MU_MOON),
    "mars": dict(g0=3.721, radius_km=3389.5, rot_vel_ms=241.2, temp0_k=215.0,
                 rho0=0.020, h_scale_m=11100.0, atm_top_km=115.0, k_sg=1.90e-4,
                 parking_alt_km=250.0, min_safe_peri_km=150.0, v_circ_ms=3430.0,
                 gamma_r=250.0, mu=MU_MARS),
    "venus": dict(g0=8.870, radius_km=6051.8, rot_vel_ms=1.81, temp0_k=310.0,
                  rho0=1.100, h_scale_m=14500.0, atm_top_km=180.0, k_sg=1.90e-4,
                  parking_alt_km=300.0, min_safe_peri_km=215.0, v_circ_ms=7152.0,
                  gamma_r=250.0, mu=None),
    "mercury": dict(g0=3.700, radius_km=2439.7, rot_vel_ms=3.03, temp0_k=340.0,
                    rho0=0.0, h_scale_m=None, atm_top_km=0.0, k_sg=0.0,
                    parking_alt_km=150.0, min_safe_peri_km=67.5,
                    v_circ_ms=2917.0, gamma_r=None, mu=None),
    "belt_ceres": dict(g0=0.284, radius_km=469.7, rot_vel_ms=92.6, temp0_k=130.0,
                       rho0=0.0, h_scale_m=None, atm_top_km=0.0, k_sg=0.0,
                       parking_alt_km=50.0, min_safe_peri_km=22.5,
                       v_circ_ms=347.0, gamma_r=None, mu=None),
    "belt_psyche": dict(g0=0.124, radius_km=111.0, rot_vel_ms=46.2,
                        temp0_k=130.0, rho0=0.0, h_scale_m=None, atm_top_km=0.0,
                        k_sg=0.0, parking_alt_km=25.0, min_safe_peri_km=11.25,
                        v_circ_ms=106.0, gamma_r=None, mu=None),
    "jupiter_io": dict(g0=1.796, radius_km=1821.6, rot_vel_ms=75.3,
                       temp0_k=110.0, rho0=0.0, h_scale_m=None, atm_top_km=0.0,
                       k_sg=0.0, parking_alt_km=100.0, min_safe_peri_km=45.0,
                       v_circ_ms=1761.0, gamma_r=None, mu=None),
    "jupiter_europa": dict(g0=1.315, radius_km=1560.8, rot_vel_ms=32.0,
                           temp0_k=102.0, rho0=0.0, h_scale_m=None,
                           atm_top_km=0.0, k_sg=0.0, parking_alt_km=100.0,
                           min_safe_peri_km=45.0, v_circ_ms=1389.0,
                           gamma_r=None, mu=None),
    "jupiter_ganymede": dict(g0=1.428, radius_km=2634.1, rot_vel_ms=26.8,
                             temp0_k=110.0, rho0=0.0, h_scale_m=None,
                             atm_top_km=0.0, k_sg=0.0, parking_alt_km=120.0,
                             min_safe_peri_km=54.0, v_circ_ms=1895.0,
                             gamma_r=None, mu=None),
    "jupiter_callisto": dict(g0=1.235, radius_km=2410.3, rot_vel_ms=10.5,
                             temp0_k=108.0, rho0=0.0, h_scale_m=None,
                             atm_top_km=0.0, k_sg=0.0, parking_alt_km=120.0,
                             min_safe_peri_km=54.0, v_circ_ms=1684.0,
                             gamma_r=None, mu=None),
}
for _b in BODIES.values():
    if _b["mu"] is None:
        _b["mu"] = _b["g0"] / 1000.0 * _b["radius_km"] ** 2
del _b

# ---- Earth orbital shells (node ids from /v1/catalog) ------------------------
EARTH_SHELLS = {
    "leo_equatorial": dict(alt_km=400.0, a_km=6778.0, inc_deg=2.5),
    "leo_return": dict(alt_km=400.0, a_km=6778.0, inc_deg=51.64),
    "leo_freeflyer": dict(alt_km=560.0, a_km=6938.0, inc_deg=28.5),
    "sso_polar": dict(alt_km=620.0, a_km=6998.0, inc_deg=97.6),
    "meo_ring": dict(alt_km=20200.0, a_km=26578.0, inc_deg=55.0),
    "geo_ring": dict(alt_km=35786.0, a_km=42164.0, inc_deg=0.2),
}

# ---- propellants (/docs/physics "Propellant Chemistry") ----------------------
# isp_base_s is the vacuum Isp before the nozzle expansion-ratio factor.
PROPELLANTS = {
    "kerolox": dict(isp_base_s=342.0, tank_mass_frac=0.042, lox_frac=0.720,
                    fuel="rp1", vacuum_only=False),
    "methalox": dict(isp_base_s=378.0, tank_mass_frac=0.048, lox_frac=0.780,
                     fuel="lch4", vacuum_only=False),
    "hydrolox": dict(isp_base_s=455.0, tank_mass_frac=0.075, lox_frac=0.857,
                     fuel="lh2", vacuum_only=False),
    "lh2_ntp": dict(isp_base_s=880.0, tank_mass_frac=0.115, lox_frac=0.0,
                    fuel="lh2", vacuum_only=True),
    "xenon_hall": dict(isp_base_s=2900.0, tank_mass_frac=0.110, lox_frac=0.0,
                       fuel="xenon", vacuum_only=True),
}
