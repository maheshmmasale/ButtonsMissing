# Draft: bm-compute-leo-1 (rocket sized for one compute cluster to LEO)

Status: DRAFT, 2026-12-12. Not sent to the sim. Needs Ryan's say-so and the single-writer
gate, with its own `idempotency_key`, before it goes anywhere.

## Action payload (`design_parametric_vehicle`)

Field names from `/docs/actions` (paraphrased read) and `astrokit.rocket.validate_stage`.
Unknown fields reject the whole batch, so check against the live schema first.

```json
{
  "name": "bm-compute-leo-1",
  "frame": "frame_launcher",
  "stages": [
    {"name": "S1", "propellant": "methalox", "propellant_mass_t": 240.0,
     "engine_count": 9, "thrust_per_engine_kn": 630.0,
     "nozzle_expansion_ratio": 16.0, "reusable": true, "dry_mass_t": 0.0},
    {"name": "S2", "propellant": "methalox", "propellant_mass_t": 48.0,
     "engine_count": 1, "thrust_per_engine_kn": 540.0,
     "nozzle_expansion_ratio": 80.0, "reusable": false, "dry_mass_t": 0.0}
  ],
  "fairing": {"diameter_m": 4.0, "length_m": 9.0}
}
```

Checked 2026-12-12 against live `GET /v1/schema`: every field above exists with these names
and ranges; on the wire the action is this object plus `"kind": "design_parametric_vehicle"`.
Designing is free (MEASURED): cash stayed $3,904,559.32 through the bm-cal-1 design receipt at
tick 865, so the receipt's "cost" is a build quote. It does use one of 80 blueprint slots.
NOT SUBMITTED: no ground-segment URL / internal key on this machine, and a direct POST would
bypass the single-writer gate.

## Payload assumed: 9.0 t (flown at 10 t)

ASSUMED kit from `data/catalog.json` module masses, not a registered blueprint:
compute_cluster 2.4 + 2 x solar_array 1.7 + radiator 1.0 + comms_relay 0.9 + frame_orbital 3.0.

## Twin evidence

`astrokit.flight2d` with `flight_sw/ascent.py`, `vehicles.STARTER_PAD`, wind shear 30 m/s,
24 dispersion seeds, server dry-mass floor (`dry_mass_t` 0).

| Case | Liftoff | Orbit | Min periapsis | Max Q | Max g |
|---|---|---|---|---|---|
| 10 t payload | 323 t | 24/24 | 193 km | 38.0 kPa | 7.1 |
| 10 t + 4.21 t unexplained dry mass | 327 t | 24/24 | 167 km | 37.8 kPa | 6.7 |

4.21 t = `vehicles.unexplained_dry_t()`, the Starter Lifter's server dry mass its stage list
does not explain; assumed to apply to a new design too. Smaller stacks (S1 180-210 t
methalox) pass at 10 t but fail every case with that mass added.

Alternative with the same margin: hydrolox S2, S1 210 t / S2 42 t, thrust 550 / 490 kN
(24/24 in all cases, min periapsis 160 km). Less propellant, but two fuels.

## Not verified

- Cost: no formula on any docs page (/docs/physics, /docs/actions, /sim read; /docs/economy is 404).
  ESTIMATE by dry-mass scaling from two receipts in `data/stream.jsonl`:
  bm-cal-1 design receipt (tick 865) $135,883 for 31.9 t dry = $4,260/t;
  Starter Lifter #2 build receipt (tick 1904) $248,861 at earth_pacific_sea_alpha (x1.25) for
  47.44 t dry = $4,197/t if uninsured, $3,886/t if it was insured (+8%, not known).
  This design: 25.1 t dry by the physics floor (S1 20.4, S2 3.5, fairing 1.1), 29.3 t if the
  server adds the same 4.21 t unexplained mass.
  -> design cost $97k-$125k; cash build at our port (x1.25) $122k-$156k; insured $131k-$168k.
  Fuel: 224.6 t LOX + 63.4 t LCH4, about $71k at the tick 1616-1618 receipt prices ($194, $436 per t).
  Per launch about $190k-$230k uninsured, vs $381,739 measured for the Starter (build + fuel).
  Whether cost really scales with dry mass (vs thrust, engines, reusable flag) is a GUESS from two points.
- Booster recovery: `reusable` only adds mass in the twin; no landing flown, no landing reserve.
- Orbit: `ascent.py` targets 280 km, so results are about 170-200 x 350 km, not the 400 km hub.
- Payload handling: `payload_mass_t` is not a design-action field; the server may differ from the twin.
- Live `/v1/catalog` and `/docs/physics` were not re-read.
