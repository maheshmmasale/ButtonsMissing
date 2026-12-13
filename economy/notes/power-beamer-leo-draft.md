# Draft: Earth-buildable power satellite (option 2, Ryan's call 2026-12-12 ~14:00)

Status: DRAFT. Not sent to the sim. Replaces the blocked kit (bp-40671), which needs an
orbital shipyard, 0.8 t refined rare and 0.9 t zero-G semiconductors. Goes through the
single-writer gate with its own idempotency keys; the live mission blocked at `kit_build`
must be cancelled or replaced (Ayush), not retried.

## Kit: frame_orbital + 3 solar_array + 2 power_beamer + 1 radiator

Every module here needs only parts and avionics (catalog `fab_*`), so it is a cash build on Earth.

| Check | Value |
|---|---|
| Mass | 10.15 t (qualified 11.6 t; Starter cargo 13.5 t) |
| Slots | 6 of 8 |
| Power | 360 kW in sun, 238 kW average at 66% sunlit, 18 kW own draw |
| Beam capacity | 280 kW (2 x 140) |
| Heat | 186 kW rejection vs 59 kW generated, bus about 291 K |
| Build at earth_pacific_sea_alpha (x1.25) | $172,500 ESTIMATE (sum of catalog import_cost) |
| Insured (+8%, pays 45% on loss) | $186,300 ESTIMATE |

Twin (`flight_sw/ascent.py`, Starter Lifter, az 87.5 to leo_equatorial, 24 dispersion seeds):
24/24 at 10.0 t and 23/24 at 11.6 t with catalog dry mass; 11/24 at 10.0 t if the 4.21 t
unexplained dry mass sits on stage 2. The team's HITL qualification at 11.6 t is the better evidence.

## Actions, in order (each its own directive and receipt)

1. Register, key `bm-power-beamer-leo-register-v1`:

```json
{"kind": "register_blueprint", "name": "power_beamer_leo", "frame": "frame_orbital",
 "modules": ["solar_array", "solar_array", "solar_array", "power_beamer", "power_beamer", "radiator"]}
```

2. Build after the registration receipt gives the blueprint id, key `bm-power-beamer-leo-build-v1`
   (`insured` is Ryan's call; `economy.first_asset.build_draft` defaults it to true):

```json
{"kind": "build_assembly", "blueprint_id": "<bp id from receipt>", "node_id": "earth_pacific_sea_alpha",
 "use_local_fabrication": false, "packed": true, "insured": true}
```

Lean alternative if launch margin matters more than capacity: 2 solar_array + 1 power_beamer
+ 1 radiator, 7.50 t, build $122,500, 140 kW beam capacity.

## Known risks (accepted with the option 2 call)

- Revenue is unproven: power_beamer sells only by tariff to other teams' assemblies; no buyer yet.
  It does not sell into the beamed_energy sector (that is solar_power_transmitter, which needs orbital materials).
- No battery: output stops in eclipse.
- A failed launch loses the only rocket and its fuel (about $380k measured) plus the kit.
- Build cost is the catalog sum, not a receipt. Cash at tick 3601 was $3,338,724.56.
