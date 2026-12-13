"""Numbers the org reasons with, each with its source. Verified against the live catalog at tick 3994 (2026-12-12).

tests/test_org_constants.py re-derives the catalog-backed ones from astrokit/tests/data/catalog_live.json.
"""

MATCH_END_TICK = 10080            # /v1/event default_match_ticks
TICK_SECONDS = 2.5                # /v1/health tick_ms
SIM_HOURS_PER_TICK = 8.64         # catalog meta
RESERVE_FLOOR_USD = 1_000_000     # team policy (same value as the swarm config reserve_usd)
LEO_PAYLOAD_T = 13.5              # Starter Lifter Mk-I capacity (quickstart)
HOME_SITE = "earth_pacific_sea_alpha"
MANUFACTURING_MULT = 1.25         # catalog earth_spaceports[home].manufacturing_cost_mult
LEO_COUPLING = 0.62               # PHYSICS_SPEC section 5, solar_power_transmitter in LEO
LEO_SUNLIT = 0.66                 # PHYSICS_SPEC section 5, sunlit duty cycle in LEO

POWER_KIT_MODULES = ("frame_orbital", "solar_power_transmitter", "solar_power_transmitter", "radiator")
POWER_KIT_COST_USD = 223_750.0    # catalog import_cost 34k + 2 x 68k + 9k = 179k, x 1.25
POWER_KIT_MASS_T = 11.6           # catalog mass_t 3.0 + 2 x 3.8 + 1.0
POWER_KIT_MWH_PER_TICK = 2.97     # 840 kW x 8.64 h x 0.62 x 0.66 / 1000

LAUNCHER_BLUEPRINT = "bp_starter_lifter_mk1"   # Starter Lifter Mk-I: the only vehicle our ascent program is qualified on
LAUNCHER_COST_USD = 248_861.0     # our build receipts seq 2231, 5091, 5156: the same price all three times
POWER_KIT2_COST_USD = 191_250.0   # our receipt seq 5111: the Earth-buildable power kit (4 solar arrays, 2 beamers, radiator), 11.0 t
POWER_KIT2_MWH_PER_TICK = 1.70    # UNVERIFIED: 480 kW x 8.64 h x 0.62 x 0.66 / 1000, same coupling as the v1 kit; no beamed revenue seen yet

FUEL_LOAD_USD = 132_221.0         # our receipts at ticks 2388-2390: LOX 80,241 + LCH4 39,329 + LH2 12,651
INSURANCE_PREMIUM = 0.08          # catalog economy.company.hull_insurance_premium
INSURANCE_PAYOUT = 0.45           # catalog economy.company.hull_insurance_payout
CREDIT_INTEREST_PER_TICK = 0.00015
SALVAGE_FACTOR = 0.8              # catalog economy.company.salvage_value_factor
ACTIVE_INFRA_MULT = 1.10          # NEV formula, PHYSICS_SPEC section 6
APPRAISAL = SALVAGE_FACTOR * ACTIVE_INFRA_MULT   # 0.88: ASSUMED appraisal of deployed infra; verify on first asset (#97)
WRECK_FACTOR = 0.05               # NEV formula
HITL_FLIGHT_USD = 2000.0
HITL_AUTONOMY_USD = 750.0
