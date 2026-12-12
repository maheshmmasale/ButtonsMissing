# astrokit

Ground-segment flight math for the Space Race hackathon, built against the
published specs (`/docs/physics`, `/docs/flight-vm`, `/docs/actions` and the
cookbooks). Pure Python, standard library only.

```
python3 tests/test_astrokit.py          # 27 tests: Kepler, Lambert, 3D RK4, azimuth
python3 tests/test_spacerace.py         # 17 tests: linter, twin, ephemeris, transfers
python3 tests/test_landing.py           # 12 tests: booster landing, powered descent
python3 tests/test_reentry_docking.py   # 16 tests: reentry, docking
python3 tests/test_ground_segment.py    # 13 tests: stream client (offline fake server)
python3 tools/lint_vm.py flight_sw/ascent.py          # check a script before upload
python3 tools/vm_budget.py                            # ops/step of every flight script
python3 examples/ascent2d_demo.py --seeds 30 --shear 52   # qualify an ascent locally
```

Units: ground library km, km/s, s, degrees; vehicles in t and kN; the flight
twin and VM telemetry in SI (m, m/s, Pa), like the sim.

## What's in it

| File | Use it for | Key functions |
|---|---|---|
| `astrokit/azimuth.py` | `launch_azimuth_deg` for Earth launches, pad corridors | `launch_azimuth_deg`, `corridor_azimuth`, `best_site`, `inclination_from_azimuth` |
| `astrokit/ephemeris.py` | Positions of `/v1/catalog` nodes at any tick | `elements_state`, `node_state`, `relative_state`, `tick_to_hours` |
| `astrokit/transfer.py` | `tof_hours` (and departure tick) for `launch_transit` | `porkchop`, `transfer_cost`, `oberth_dv`, `check_tof_hours` |
| `astrokit/rocket.py` | Stage sizing, refuel amounts, nozzle model | `propellant_for_dv`, `propellant_split`, `dry_mass_floor_t`, `validate_stage` |
| `astrokit/flight2d.py` | Local twin of the server's 0.5 s polar RK4 ascent | `build_vehicle`, `fly_ascent`, `sweep`, `dispersion_cases`, `load_vm_script` |
| `astrokit/landing2d.py` | Twins for `booster_landing` (RTLS / ASDS) and `powered_descent` | `fly_booster_landing`, `fly_powered_descent`, `sweep` |
| `astrokit/reentry2d.py` | Twin for `atmospheric_reentry` (heating, ablation, lift, chutes, retro) | `fly_reentry`, `entry_corridor`, `sweep_reentry` |
| `astrokit/docking.py` | Clohessy-Wiltshire twin for `orbital_docking`, closed-form CW | `fly_docking`, `cw_state`, `cw_targeting` |
| `flight_sw/*.py` | Upload-ready `step(telem, mem)` for ascent, booster_landing, powered_descent, reentry, docking | tunables at the top of each |
| `ground_segment/` | Stream ingestor (WebSocket -> SQLite), REST client, 1 s daemon, guarded test-stand helper | see `ground_segment/README.md` |
| `tools/lint_vm.py` | VM grammar / size check before you pay for HITL | `lint(source, entry)` |
| `tools/vm_budget.py` | Peak bytecodes/step of each script (proxy for the 4,000 ops budget) | |
| `examples/ascent2d_demo.py` | Template for "qualify locally before HITL" | edit `VEHICLE` |
| `astrokit/kepler.py`, `lambert.py`, `rk4.py` | General two-body tools and a 3D RK4 (not the sim's flight model) | `kepler`, `elements`, `lambert`, `propagate` |

## Quick use

```python
import astrokit as ak
from astrokit import flight2d

# 1. Launch azimuth (send this as launch_azimuth_deg). Use the pad's corridor
#    from GET /v1/catalog .earth_spaceports[].
pad = {"id": "cape", "lat_deg": 28.57, "min_azimuth_deg": 35.0, "max_azimuth_deg": 120.0}
best = ak.corridor_azimuth(pad["lat_deg"], pad["min_azimuth_deg"],
                           pad["max_azimuth_deg"], 51.64)       # leo_return
best["az_deg"], best["dv_plane_ms"]          # 44.963, 0.0
ak.best_site(catalog["earth_spaceports"], 97.6, alt_km=620)   # rank pads for sso_polar

# 2. Transfers: tof_hours from catalog elements (server does the Lambert).
nodes = catalog["nodes"]
best, table = ak.porkchop(nodes, "earth", "mars",
                          depart_ticks=range(now, now + 300),
                          tof_hours_list=ak.frange(3000, 8000, 50))
best["depart_tick"], best["tof_hours"], best["dv_total"]   # wait, then launch
ak.porkchop(nodes, "leo_return", "geo_ring", range(now, now + 20), ak.frange(3, 9, 0.02))

# 3. Refuel exactly what a burn needs
t = ak.propellant_for_dv(best["dv_eject"] * 1000, isp_s=380, m0_t=120)
ak.propellant_split("methalox", t)      # {"lox_tonnes": ..., "lch4_tonnes": ...}

# 4. Qualify flight software locally (same file you upload)
veh = flight2d.build_vehicle(stages, fairing, payload_mass_t=10)
r = flight2d.fly_ascent("flight_sw/ascent.py", veh, lat_deg=28.57,
                        az_deg=best["az_deg"], target_alt_m=400e3)
r["outcome"], r["apoapsis_m"], r["periapsis_m"], r["peak_q_pa"], r["peak_g"]
ok, results = flight2d.sweep("flight_sw/ascent.py", veh,
                             flight2d.dispersion_cases(30), lat_deg=28.57,
                             az_deg=best["az_deg"], live_wind_shear_ms=40)
```

## Facts from the docs that this is built on

- **Azimuth.** The server computes `cos(inc) = cos(lat) * sin(az)`, which is
  the *inertial* azimuth relation, so `launch_azimuth_deg()` returns that
  value (the cookbook's Cape -> leo_return check gives 45.0 deg; the exact
  answer is 44.963). The rotating-frame heading a real rocket flies
  (`rotating_azimuth_deg`, 42.8 deg) would land at 53.4 deg inclination and
  cost ~0.24 km/s of plane change. On the flight stand an out-of-corridor
  azimuth is a free 400; `launch_transit` requires the corridor too.
- **Constants** (`constants.py`): Earth radius 6371.0 km, no J2,
  `MU_MOON = 4904.8695`, rotational assist 465.1 m/s at the equator,
  8.64 h (31,104 s) per tick, the planetary table, Earth shells, propellants.
- **Flight VM.** `def step(telem, mem) -> dict` every 0.5 s; `import math`
  and the listed builtins (including `clamp`); 4,000 ops/step, 12 M/flight,
  64 KiB `mem`, 24,576-byte source. Telemetry is 2D polar SI with no
  apoapsis/periapsis helpers. There is no auto-SECO: the script must return
  `throttle: 0.0` inside the envelope.
- **Ascent envelope.** RUD above max Q (52 kPa, 14 kPa if the fairing goes
  inside the atmosphere), `Q * sin(aoa) > 0.3 * max_q` above 5 kPa, unfaired
  heating > 280 kW/m^2, or > 13 g. Success: periapsis >= 145 km, e < 0.22,
  apoapsis < 4 x target, and an explicit SECO.
- **Transfers.** You send `tof_hours` (1..200,000); the server evaluates a
  patched-conic Lambert at (departure, tof) with Oberth burns from parking
  orbits (Earth 220 km, Moon 100 km, Mars 250 km, ...).

## The ascent template (`flight_sw/ascent.py`)

Vertical rise, pitch kick, zero-aoa gravity turn on the *surface-relative*
flight-path angle (a tailwind can otherwise stall the turn), a bent turn for
lower stages, then a linear-radial-acceleration law on the last stage that
arrives at the target altitude with zero radial speed. Max-Q throttle bucket,
g-limit (drops engines below the 0.32 floor), staging on empty tanks,
fairing after 112 km, SECO when periapsis >= 92% of target (or on overshoot,
circular speed, or nearly dry tanks).

With the demo vehicle (2-stage methalox, 398 t, 10 t payload) in the twin:
Cape -> leo_return 405 x 378 km, peak Q 39 kPa, 8.5 g, ~86 Python line
events per step. 180/180 dispersed runs (atm/thrust/wind, live shear 0 and
52 m/s) reach orbit for leo_return, 560 km / 28.6 deg and sso_polar from
34.7 N. sso_polar has almost no propellant margin with this vehicle.

Set `N_STAGES` to your vehicle and re-tune the constants at the top with
`fly_ascent`/`sweep`; the official cookbook skeleton also runs in the twin.

## The other flight phases

Built from /docs/physics 4.3 and /docs/flight-vm; every choice the docs leave
open is listed at the top of each twin module. Results in the twins:

| Script | Result |
|---|---|
| `booster_landing.py` | ASDS at 300 km downrange: 200/200 per fuel level (15-40 t), touchdown ~1.2 m/s (limit 3.5), peak Q <= 45 kPa, <= 11.5 g; 100/100 in 50 m/s shear. RTLS from the stand's start state works with >= 45 t (82/100 at 40 t). |
| `powered_descent.py` | 700/700 landed on Moon, Mars, Mercury, Ceres, Psyche, Phobos, Deimos at slopes 0-50 deg (divert below 800 m, anchor on microgravity); worst touchdown 1.85 m/s. |
| `reentry.py` | LEO entry: 5 g, 1.0 MW/m^2, 8% of a 0.6 t ablator, lands 5.6 m/s. 11 km/s lunar return: 6.7 g. 120/120 dispersed runs landed; heavy capsules use a retro stage. |
| `docking.py` | Captures from 9 start positions in 95-647 s with < 37 kg RCS; 25/25 dispersed. |

Op budget (`tools/vm_budget.py`, peak CPython bytecodes per step): ascent
529, booster_landing 2,420 (its impact predictor; `PRED_MAX_IT` caps it),
powered_descent 1,455, reentry 177, docking 166, against 4,000 ops/step.

Things to confirm with the stand before relying on them:
- Chute-only reentry in wind: surface wind is 0.32 x live shear in the
  model, so above ~15 m/s of shear the sideways drift alone breaks the
  8 m/s touchdown limit, and the retro burn (air-relative) can't fix it.
- ASDS: the twin also requires landing within 1.5 km of the droneship
  (`asds_radius_m`); the docs only state the 20-680 km downrange band.
- Default start states for powered descent, reentry (atm top, inertial
  entry speed) and docking (300 m behind on V-bar) are assumptions.

## Ground segment

`ground_segment/` follows the stream-ingestor and hybrid-swarm cookbooks:
ticketed WebSocket into SQLite keyed by (stream_epoch, seq) with gap and
`stream_lagged` backfill, a REST client with catalog caching, a
deterministic 1 s daemon with idempotency keys from (mission, step, tick),
and a test-stand helper that refuses to spend $2,000 unless the script lints
and the azimuth is inside the pad corridor. Token from `SPACERACE_API_TOKEN`.
Tests run fully offline against a local fake server. Receipt matching
(`action_receipt` carries no idempotency key) is a guess; see its README.

## Match-day calibration

1. **One cheap HITL ascent** with `flight_sw/ascent.py` and the same
   vehicle. Compare `flight_playback` (`achieved_apoapsis_m`,
   `achieved_periapsis_m`, `peak_q_pa`, `delta_v_expended_ms`,
   `propellant_used_t`) with `fly_ascent` for the same inputs. The twin's
   guesses are listed at the top of `flight2d.py` (axial-load definition,
   RK4 force evaluation, fairing mass when `mass_t` is omitted, no-fairing
   behaviour, whether a SECO outside the envelope ends the flight).
2. **VM grammar.** The linter errors on what the docs forbid and warns on
   what they don't mention (keyword args, comprehensions, list methods
   other than `.get`, f-strings). Compile errors are free on the flight
   stand, so test any construct you want before relying on it.
3. **Catalog fields (verified, issue #4).** Real names: `nodes[].id`,
   `orbital_elements.{a,e,inc_deg,lon_asc_node_deg,arg_periapsis_deg,
   mean_anomaly_0_deg,period_hours,parent}`; `a` is AU for `parent == "sun"`,
   km elsewhere. The raw catalog has no Earth/Moon/Jupiter centre nodes: use
   `astrokit.catalog.prepare_catalog()` before `porkchop`. See
   `docs/catalog-and-nev.md`.
4. **Earth rotation per tick** is sidereal, 129.955 deg/tick (verified; the
   docs' 129.6 is a 24 h day and is wrong).

## Limits

- Lambert is zero-revolution, and rejects transfer angles within 0.01 deg of
  0/180; `porkchop` skips those cells, so use a fine `tof_hours` grid.
  Departures are tick-quantised: LEO->GEO lands ~5% above Hohmann.
- `porkchop` cannot depart from the central body itself (e.g. Earth ->
  Moon); plan from the orbit node you are in (`leo_return` -> `moon`).
- Op counting: the twins' `count_ops` reports Python line events;
  `tools/vm_budget.py` counts bytecodes, a closer proxy. Neither is the
  VM's own unit.
- Ground segment has only been tested against a fake server.

## Changes in v4

1. Twins and flight scripts for booster_landing, powered_descent,
   atmospheric_reentry and orbital_docking.
2. `ground_segment/` stream client, REST client, daemon, test-stand guard.
3. `tools/vm_budget.py`; the booster script's predictor was capped after it
   measured ~8,600 bytecodes/step (now ~2,400).

## Changes in v3 (from the docs review)

1. `launch_azimuth_deg` now returns the server's (inertial) value; the old
   rotating-frame function is `rotating_azimuth_deg`. New `corridor_azimuth`
   and corridor-aware `best_site` (catalog records accepted).
2. Constants replaced with the sim's (R = 6371 km, no J2, MU_MOON, tables).
3. New `ephemeris.py`, `transfer.py`, `rocket.py`, `flight2d.py`,
   `flight_sw/ascent.py`, `tools/lint_vm.py`, `examples/ascent2d_demo.py`,
   `tests/test_spacerace.py`.
4. Removed `onboard/onboard.py` (written for a stricter VM than the real
   one, 3D km inputs instead of 2D SI telemetry), its test, and the 3D
   `examples/ascent_demo.py` (its vehicle pulled ~24 g, a RUD on the server).
5. Earlier fixes: `sweep_tof` skips non-converging candidates; `best_site`
   and `frange` validate their inputs.
