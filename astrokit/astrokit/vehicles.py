"""Known vehicle definitions for the local flight twin (stdlib only).

STARTER_LIFTER is the company's real starting rocket (bp_starter_lifter_mk1), copied from the
server's cached blueprint: explicit stage dry masses, fairing mass and max-Q.

  from astrokit import flight2d, vehicles
  veh = vehicles.starter_lifter()                   # payload 0 t
  r = flight2d.fly_ascent(step, veh, **vehicles.STARTER_PAD)
"""
import copy

STARTER_LIFTER = {
    "stages": [
        {"name": "Booster-S1", "propellant": "methalox", "propellant_mass_t": 410.0,
         "engine_count": 9, "thrust_per_engine_kn": 890.0,
         "nozzle_expansion_ratio": 16.0, "reusable": True,
         "dry_mass_t": 31.62721739130435},
        {"name": "Upper-S2", "propellant": "hydrolox", "propellant_mass_t": 110.0,
         "engine_count": 2, "thrust_per_engine_kn": 580.0,
         "nozzle_expansion_ratio": 78.0, "reusable": False,
         "dry_mass_t": 9.988695652173911},
    ],
    "fairing": {"diameter_m": 4.8, "length_m": 12.5,
                "mass_t": 1.6153846153846154, "max_q_pa": 54000.0},
    "payload_mass_t": 0.0,
    "cargo_capacity_t": 13.5,
}

# The server's total dry mass (blueprint dry_mass_t) minus stage dry + fairing = mass the stage
# list does not explain (frame / avionics?). Unknown where it sits, see starter_lifter().
SERVER_TOTAL_DRY_T = 47.443297658862875

# earth_pacific_sea_alpha, az 87.5, target leo_equatorial (400 km)
STARTER_PAD = dict(lat_deg=0.05, az_deg=87.5, target_alt_m=400000.0,
                   elevation_m=22.0, live_wind_shear_ms=7.12)


def unexplained_dry_t():
    s = STARTER_LIFTER
    return SERVER_TOTAL_DRY_T - sum(x["dry_mass_t"] for x in s["stages"]) \
        - s["fairing"]["mass_t"]


def starter_lifter(payload_t=0.0, extra_dry_t=0.0, extra_on=1):
    """Twin vehicle for the Starter Lifter. extra_dry_t adds unexplained dry mass to stage
    `extra_on` (0 = S1, 1 = S2); pass unexplained_dry_t() for the pessimistic case."""
    from . import flight2d
    spec = copy.deepcopy(STARTER_LIFTER)
    spec["stages"][extra_on]["dry_mass_t"] += extra_dry_t
    return flight2d.build_vehicle(spec["stages"], spec["fairing"], payload_t)
