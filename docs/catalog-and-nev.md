# Live catalog field names, frames, constants and NEV (issue #4)

Everything here was checked against the **live match** data recorded by the
recorder (`GET /v1/catalog` at tick 34, `GET /v1/company/state` at ~tick 34,
whoami at tick 207, 300+ `telemetry_pulse` packets). Fixtures:
`astrokit/tests/data/{catalog_live,nev_live,telemetry_pulse_live}.json`; tests:
`astrokit/tests/test_catalog_live.py`, `ground-segment/tests/test_cash_drain.py`.
No metered call was made for this work.

## 1. Catalog nodes (`/v1/catalog` `.nodes[]`, 96 of them)

```
node:  id, name, kind (surface|orbital|asteroid), body_id, radius_km, gravity_ms2,
       has_atmosphere, atmosphere_aerobrake_max, ambient_temp_k, solar_flux,
       lighting_mode, ticks_to_lighting_change, is_market_hub, collision_risk_pct,
       orbital_debris_t, orbital_elements{...}, state_vector{...}
orbital_elements: a, e, inc_deg, lon_asc_node_deg, arg_periapsis_deg,
       mean_anomaly_0_deg, period_hours, parent, lat_deg, lon_deg
state_vector:     pos_km[3], vel_kms[3], earth_dist_km, helio_r_au, irradiance_wm2,
       light_time_s, true_anomaly_deg
top level: tick, sim_hours, meta{sim_hours_per_tick, default_match_ticks, ...},
       nodes, earth_spaceports, space_catalog, economy{company,market}, macro_economy,
       modules, recipes, processes, spot_prices_*, active_shocks, recent_impacts
```

| astrokit guessed | real |
|---|---|
| `semi_major_axis_km` | `a` (**AU when `parent == "sun"`, km in every other frame**) |
| `eccentricity`, `inclination_deg` | `e`, `inc_deg` |
| `mean_anomaly_epoch_deg`, `orbital_period_hours` | `mean_anomaly_0_deg`, `period_hours` (0 = static node) |
| `parent` / `parent_body` / ... | `orbital_elements.parent` (and `id` for the node id) |

* `state_vector.pos_km` is **heliocentric, Y-up**: catalog `(x, y, z)` = astrokit `(x, z, -y)`
  (astrokit is ecliptic, z north). `vel_kms` is relative to the node's *parent frame*, not heliocentric.
* Elements reproduce `state_vector.pos_km` to **< 1 km** for all Sun-frame nodes and, after
  `catalog.prepare_catalog()`, for all 32 non-surface nodes (e.g. mars 207,565,562 km, apophis
  157,655,492 km from the Sun). The sim is the real **J2000 ephemeris** (Earth at tick 34: longitude
  112.86 deg, 0.98355 AU).
* **Missing in the raw catalog:** no centre node for Earth, Moon or Jupiter. `earth` and `moon` are
  *surface points* with `parent == themselves` (`a` = body radius), the `sun` node is a solar array at
  0.22 AU, Jupiter has no node, and the Lagrange frames (`earth_moon_l1/l2/l4`, `sun_earth_l1`) have none.
  astrokit used to die with "parent cycle" on every Earth-orbit node. Fix: `ephemeris` treats a
  self-parent / `sun` as a chain root and accepts the real names/units;
  `catalog.prepare_catalog()` recovers each centre from child orbit nodes, fits the Earth/Moon/Jupiter
  orbits (Moon fit = a 384,400, e 0.0549, i 5.145, RAAN 125.08, argp 318.15: the real J2000 mean elements),
  borrows the catalog periods (Moon 655.728 h, Earth 8766 h), and approximates the L-point frames as
  Earth-centred (`approximate_frame`, a few % off). The Earth/Jupiter heliocentric *velocity* is an
  ASSUMED J2000 orbit shape phased by the catalog position; exact at the catalog tick, two-body after.
  Re-fetch the (free) catalog near departure to re-anchor.
* Surface nodes (spaceports): their `orbital_elements` model spin about the centre (inc 0, M0 0, lon in
  `lon_deg`), so `node_state` is **not** a surface position for them.

Sanity (prepared real catalog): LEO(2.5 deg)->GEO 4.16 km/s (Hohmann 3.9); LEO->low lunar orbit eject
3.39 + capture 0.76; Earth->Mars best window tick ~1280 (~Apr 2001, the real window): eject 3.71 +
capture 2.56 = 6.26 km/s, v_inf 3.30 out / 3.51 in; Earth->Venus 7.1 km/s.

## 2. `earth_spaceports[]` (50)

`id, name, region, archetype, lat_deg, lon_deg, elevation_m, min_azimuth_deg, max_azimuth_deg,
manufacturing_cost_mult, propellant_cost_mult, base_clear_weather_prob` — all match what
`azimuth._site_fields`, `best_site` and the test-stand corridor check read. Home pad
`earth_pacific_sea_alpha`: lat 0.05, lon -154, corridor **[0, 180]**, mfg x1.25, propellant x1.22.
Mismatch found: **corridors can be negative or > 180** (e.g. `[-25, 95]`, `[10, 195]`) and the
local check was literal, so a valid 350 deg (= -10) launch would have been refused. Now:
`azimuth_in_corridor` compares modulo 360 (ASSUMED the sim does too) and `corridor_azimuth` also
returns `az_in_corridor_deg`, the heading written inside the literal `[min, max]`.

## 3. Constants

| item | astrokit | live catalog | verdict |
|---|---|---|---|
| radius earth/moon/mars/venus/mercury | 6371 / 1737.4 / 3389.5 / 6051.8 / 2439.7 | identical `radius_km` | OK |
| shell `a` leo_eq/leo_ret/freeflyer/sso/meo/geo | 6778/6778/6938/6998/26578/42164 | identical | OK |
| `sim_hours_per_tick`, `default_match_ticks` | 8.64, 10080 | 8.64, 10080 | OK |
| mu_* | docs values | **not published** | docs only |
| gravity_ms2 | docs table (moon 1.625) | display value (moon 1.622, earth 9.81) | catalog is rounded/real-world; keep docs |
| Earth rotation | docs "129.6 deg/tick" | **129.955 deg/tick (sidereal 23.93447 h)** | **fixed** `EARTH_DEG_PER_TICK`: spaceport `true_anomaly_deg` = rotation + lon to 3 decimals |

The catalog also publishes `economy.company` constants worth knowing: `starting_cash` 4,000,000,
`salvage_value_factor` 0.8, `inventory_liquidation_factor` 0.85, `surface_inventory_liquidation_factor`
0.08, `hull_insurance_payout` 0.45 / premium 0.08, `credit_interest_per_tick` 0.00015, `max_credit_line`
1,000,000, `dsn_free_full_polls_per_window` 1, `dsn_window_ticks` 32, **`dsn_downlink_fee_per_mb` 6000**,
`hitl_flight_fee_usd` 2000, `hitl_autonomy_fee_usd` 750, `earth_pad_storage_t` 2400.

## 4. NEV

Docs (`/docs/physics` section 6): `NEV = Liquid Cash + Escrowed Cash + Appraised Active Off-Earth
Infrastructure (1.10x active; <= 5% health -> 0.05x) + Active Fleets, Stowed Kits, Recovered Boosters &
Secondary Earth Pads + Conservative Hub Stockpiles - Credit Debt`.

The state's `score` object names the terms, and the live numbers reconcile exactly:

```
NEV = cash + escrowed_cash + infrastructure_value + fleet_value
      + earth_pads_and_boosters_value + inventory_value + depot_inventory_value - credit_debt
whoami tick 8:   4,159,271.12 = 4,000,000.00 + 159,271.12
whoami tick 207: 4,154,658.77 = 3,995,387.65 + 159,271.12   (NEV - cash unchanged after ~200 idle ticks)
fleet_value 159,271.12 = starter lifter cost_basis 199,088.90 x economy.company.salvage_value_factor 0.8
```

* The "extra ~159k" is **the starting fleet** (one `asm_starter_lifter_1`, health 1.0, idle on the
  home pad), appraised at **0.8 x cost_basis**. The home pad itself counts **0**
  (`earth_pads_and_boosters_value` = 0), no kits, no stock.
* `score.asset_salvage_value` equals `fleet_value` here; it is the same quantity, not an extra term.
* Not independently verified (all 0 in every sample): the infrastructure 1.10x / 0.05x rule,
  inventory and depot valuation factors, booster/secondary-pad appraisal, and whether `penalties`
  (0 so far) is subtracted. `astrokit.nev.nev_from_score` returns the residual so a missing term shows up.
* Consequence for strategy: every dollar of cash is a dollar of NEV; the fleet is worth 80% of cost.

## 5. Cash drift (~$22/tick with no actions) = DSN overage, not operating cost

* Cash is exactly 4,000,000 through tick 40, then drops in lumps of **$207.6 - $213.1** (sometimes
  2-3 lumps in one tick); 274 charges / -$58k by tick 524, rate rising from ~0.3 to ~1 charge per tick.
* The catalog has **no per-tick operating cost** (`local_fab_cash_overhead` 0, interest only on debt = 0).
* Lump size = response bytes x `dsn_downlink_fee_per_mb` ($6000/MB): ~35 KB -> $208 (a full state JSON
  is 37.5 KB -> $225), inside the documented compact-pull overage band ($150-$5,000) and varying with
  weather-field size (clear ~$207.7, scrub/caution ~$210-213).
* The recorder's logs show it makes no repeated metered calls and its `dsn_budget` table is empty, so the
  payer is a caller outside our guard (browser tab, MCP client, or a script). Watch it with
  `python3 ground-segment/scripts/cash_drain.py --bucket 10` (read-only); the count per bucket should fall
  to 0 once the caller is stopped. The cause is inferred from amounts/timing, not observed directly.
