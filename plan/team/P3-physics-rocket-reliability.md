# P3 — Physics, Rocket Failures & Validating Agent-Proposed Rocket Methods

**Name:** ____________ · **Owns:** `src/groundseg/physics/`, `src/groundseg/vm.py`, `flight_sw/`, `tools/{lint_vm,sweep,hitl_flight}.py`, gate safety checks.

## Already built (11:25)
- `physics/astro.py` azimuth/plane-change (**golden test passes: (45.0, 288.83, 3.95)**), vis-viva apsides, Hohmann, Oberth.
- `physics/kepler.py` J2000 propagation with hierarchical parents (catalog units: `a` in **AU for parent `sun`, km otherwise**, server mean motion from `period_hours`).
- `physics/lambert.py` universal-variable Lambert (matches analytic Hohmann to 1e-6) + `porkchop()`.
- `physics/rk4.py` 0.5 s polar RK4 twin per spec (atmosphere, jet-stream wind, Cd model, back-pressure, 0.32 throttle floor, staging, fairing 14 kPa trap, RUD limits, insertion criteria). **Assumption to calibrate:** fairing mass 2.0 t, staging bookkeeping.
- `vm.py` linter + local runner with VM builtins (`clamp`, `sqrt`, …).
- **`flight_sw/ascent_v1.py`**: altitude-scheduled gravity turn + **AoA limiter** (q·sin AoA ≤ 18% maxQ) + Max-Q bucket + explicit SECO. **Local result: 100/100 seeds pass at az 87.5°, payload 0–13.5 t, live shear 0–52 m/s; orbit ≈162×205 km; peak Q 30.8 kPa (57%); ≥18.7 t propellant margin.**
- `flight_sw/site_fdir_v1.py` (cookbook FDIR), `flight_sw/booster_landing_v0.py` (**draft, untested**).

## Home pad facts
Odyssey Sea-Launch Alpha: lat 0.05°, corridor **0–180°**, elev 22 m, clear-weather prob 0.73. Best shells: `leo_equatorial` az **87.5°** (Δv_plane 0.07 m/s), `leo_freeflyer` az 61.5°, `leo_return` az 38.25°. SSO is effectively out of reach from here (1 km/s plane change).

## Your next steps
| By | Task | Done when |
|----|------|-----------|
| **NOW** | `python3 tools/hitl_flight.py flight_sw/ascent_v1.py --az 87.5 --payload <kit mass> --confirm` ($2,000). Compare HITL apsides/peak-Q with the twin; adjust `fairing_t` if off | `qualification_runs` pass=1 |
| then | **Go/no-go M1:** `python -m groundseg.missions first_orbit --az 87.5 --dest leo_equatorial [--kits <kit>] --human-approved` with `GATE_MODE=live` | `flight_logs.outcome=success` |
| 12:30 | Booster-landing twin (spec: C_d 1.15, A_ref, ≤3.5 m/s, RTLS ≤1.5 km / ASDS 20–680 km) → sweep v0 → HITL with `booster_script` | recovered = true in HITL |
| 13:00 | Autonomy stand for `site_fdir_v1` on `lunar_night`, `cme_storm`, `high_heat`, `orbital_conjunction` ($750 each) **before** deploying any station | all `survived` |
| 13:30 | LEO→GEO leg: `tof_hours` ≈ 5.29 (Hohmann; Δv 2.40 + 1.46 km/s) — needs a vehicle with ~3.9 km/s after LEO; size with `Stage.dry_mass()` + Tsiolkovsky | proposal ready for P4 |
| 14:00 | Porkchop for Moon/Mars pathfinder using `Ephemeris(catalog)` | best (depart_tick, tof_hours) table |

## How you keep agent-proposed rocket methods safe
1. Every program (human or agent) → `lint_vm` → `tools/sweep.py --seeds 100 --shear 40` must be 100% → HITL → `qualification_runs.pass=1`. The gate marks `bind_flight_software` of anything else as `needs_human`.
2. Every failure (`flight_logs.outcome != success`) becomes a new sweep scenario (seed/shear/payload) — regression suite only grows.
3. Vehicle designs: dry-mass floor + Tsiolkovsky with ≥10% Δv margin, T/W at liftoff ≥ 1.2, limits from `/docs/actions`.

## What you show judges
The sweep output (100/100), the AoA-limiter fix story (headwind made v0 fail 25–33% → v1 100%), HITL vs twin comparison, flight trace.
