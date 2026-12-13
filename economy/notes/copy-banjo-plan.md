# Plan: copy the leaders' loop (launch a revenue sat, reinvest, repeat)

Status: DRAFT for Ryan, written at tick ~3,820 (13:45 PT, 12 Dec). Nothing here has been sent.
Every spend below needs Ryan's say-so and goes through the single-writer gate with its own
`idempotency_key`. Decision note for issue 94.

## 0. OUTCOME (executed by Ryan's session, ticks 3,944 to 4,071): launch worked, satellite is dying

- Built bm-compute-leo-1 on Earth (bp-41134, kit-41135, $231,250; compute DOES build on Earth).
- Flight stand at 11.95 t passed ($2,000). Autonomy stand high_heat survived ($750).
- Launch flt-41230 reached 274.7 x 306.8 km at tick 3,986. Kit deployed as asm-41253 at tick 3,992.
- Revenue was real: about $420 per tick for 30 ticks ($13,209 total).
- Then two failures:
  1. Health fell 1% per tick from the first tick in orbit, with no fault flag, the same as both
     lifters at leo_equatorial. `auto_repair` / `repair_kw` did not stop it. Cause unknown
     (debris wear at leo_equatorial is the leading guess; our two lifters shattered there).
  2. At tick 4,023 duty collapsed (revenue about $2, later about $20 per tick). Cause unknown.
- Lifter #2 overheated and shattered at tick 4,012 (expected loss, but it added 13.3 t of debris).
- NEV $3,540k before, $3,178k at tick 4,071, heading to about $3.12M when the satellite wrecks.
- Banjo data query (tick 4,131, $80 escrowed for 2 queries, 1 used): their store holds only public data, so it
  cannot show where other teams' satellites are. Unique collisions and debris added per orbit since tick 326:
  leo_return 81 / 876 t, sso_polar 26 / 259 t, leo_freeflyer 11 / 103 t (none since tick 2,015),
  leo_equatorial 10 / 113 t, meo_ring 6 / 48 t, geo_ring 0. leo_equatorial is not unusually dirty, so
  "debris wear" is not confirmed as the cause. Other top teams' orbit value does not decay at 1% per tick.
- CAUSE FOUND (tick 4,178). Compact telemetry of the wreck: `last_output_note: "debris shrapnel (38.9t)"`,
  `insured: false`, fee $0. The free public `/v1/catalog` lists live `orbital_debris_t` per node:
  sso_polar 138.7, meo_ring 59.9, **leo_equatorial 38.6 (ours)**, leo_freeflyer 7.2, geo_ring 1.1,
  **leo_return 0.004**. We fly to a dirty orbit; leo_return is clean. Check this number before any launch.
- **Do not relaunch to leo_equatorial until the health loss is explained.** Sections below are the
  original plan and are superseded by this.

## 1. What changed 10 minutes ago

The power kit cannot be built on Earth. Receipt, tick 3,767 (cash unchanged, so the rejection cost $0):

> blueprint 'bm-power-leo-1' requires Vacuum Orbital Shipyard assembly (use_local_fabrication=true at
> an orbital node with a deployed shipyard_core and required off-Earth BOM: 0.80t refined_rare,
> 0.90t zero_g_semiconductors)

Launch 2 was approved with that kit, so launch 2 currently has no payload. Only 6 of 70 teams have
a shipyard. Power beaming is out of reach for us today.

## 2. Recommendation

Put a **compute satellite** on launch 2, then rebuild the rocket and repeat while each launch still pays.
Do not buy ascent software: ours is proven (one live orbit, stand passes at 0, 10 and 11.6 t).

Why compute even though the price has fallen: it is the only revenue module other teams are known
to have built on Earth and flown on this rocket (listing lst-38239, "flown live"), and it still pays.

| Sector, tick 3,448 | Price | Crowding | One sat earns |
|---|---|---|---|
| orbital_compute | $157 (was $441 at tick 830) | 4.5x demand | about $700 per tick |
| beamed_energy | $336 | 0.66x | needs a shipyard |

## 3. The kit

`bm-compute-leo-1`: frame_orbital + compute_cluster + 3 solar_array + 2 radiator + battery_bank.

| Check | Value | Limit |
|---|---|---|
| Mass | 11.95 t | 13.5 t; ascent is qualified at 11.6 t, so one $2,000 stand run |
| Slots | 7 | 8 |
| Average power margin | +51 kW | > 0 |
| Bus temperature (T^4 law) | 306 K | < 335 K |
| Build cost | $231,250 (import $185,000 x 1.25) | |
| Insured (+8%) | $249,750 | pays back 45% on loss |

## 4. Money (model: `economy.nev_model.launch_econ`, P(success) 0.9, insured, earnings to tick 10,080)

Launch 2 uses the rocket already built and fuelled, so its only new cash is the kit.
Each later launch needs a new rocket ($248,861) and fuel ($132,221): $630,832 with the kit.

| Launch | Earning from tick | Cost | Expected NEV change at $157 | at $100 |
|---|---|---|---|---|
| 2 | 4,100 | $249,750 cash + $199,089 rocket value given up | +$3.5M | +$2.2M |
| 3 | 4,600 | $630,832 | +$3.0M | +$1.8M |
| 4 | 5,100 | $630,832 | +$2.7M | +$1.6M |
| 5 | 5,600 | $630,832 | +$2.4M | +$1.4M |
| Total | | $2.14M cash | **+$11.6M** | **+$6.9M** |

- Cash $3.34M, floor $1M: all four fit ($2.14M) before any revenue comes in.
- Where that lands: NEV about $10M to $15M. Today #2 is $13.5M and #5 is $7.2M. Banjo is $52M.
- A relaunch stops paying if its revenue would start after tick ~9,000 to 9,400.
- Break-even compute price for a relaunch earning from tick 5,100: $22.
- Every tick of delay on a working sat costs about $450 to $700.

## 5. Draft actions, in order (NOT sent)

Field names are from `orbit_mission.ACTION_FIELDS` and the issue text. Unknown fields reject the
whole batch, so check each against live `GET /v1/schema` first.

1. Register the blueprint (free):
   ```json
   {"kind": "register_blueprint", "name": "bm-compute-leo-1", "frame": "frame_orbital",
    "modules": ["compute_cluster", "solar_array", "solar_array", "solar_array",
                "radiator", "radiator", "battery_bank"]}
   ```
2. Build it packed and insured, about $249,750:
   ```json
   {"kind": "build_assembly", "blueprint_id": "<id from step 1 receipt>",
    "node_id": "earth_pacific_sea_alpha", "use_local_fabrication": false,
    "packed": true, "insured": true}
   ```
   **This step is also the test.** compute_cluster lists the same off-Earth materials as the
   transmitter (0.3 t rare, 0.75 t semiconductors), so the server may reject it the same way.
   A rejection costs $0; if so, stop and go to section 7.
3. Flight stand, $2,000: ascent with 11.95 t. Autonomy stand, $750: payload program on a compute load.
4. Payload survival program. Ours (2fcedd98933f) was qualified for the power kit; the flight team
   decides whether it is power-aware enough for a 180 kW cluster. If not, buy one (about $7,000):
   ```json
   {"kind": "propose_p2p_contract", "counterparty_id": "co-36906",
    "terms": {"kind": "software_license", "program_id": "edge-38218"},
    "payment": 7000, "duration_ticks": 50}
   ```
   Payment is escrowed until settlement. Run one $750 autonomy stand before trusting it.
5. Launch with Dan's existing sequence (`launch.py`: bind ascent, launch with the kit, deploy_kit,
   bind the payload program in the same run). Watch `orbital_compute_revenue_usd`.
6. Repeat for launches 3 to 5: `build_assembly` of the starter lifter ($248,861), fuel ($132k),
   steps 2 and 5. No new stand runs if mass and software are unchanged.

## 6. Stop rules

- Stop after any failure until the cause is known.
- Stop when `python3 -m economy.launch_decision` says dNEV <= 0 (it uses the match-end horizon).
- Keep the $1M cash floor.
- Re-check the compute price before each relaunch: `python3 -m economy.market_watch --once`.

## 7. If the compute kit is rejected too

Then no revenue module can be built on Earth, and the options are, in order:
1. Ask a shipyard owner to build our registered power blueprint (bp-40671) for a fee
   (`commission_shipyard_build`). Six teams have a shipyard; New Atlantis is #3.
2. Sell what we already own: the survival autopilot licence (issue 108).
3. Stop spending; we would be near the passive pack at $3.5M.

## 8. What I do not know

- Whether compute builds on Earth (see step 2). The evidence is other teams' listings, not a receipt of ours.
- What Banjo actually owns. Other teams' details are blanked; Banjo sells that data at $150 a query.
- Downlink: revenue may be capped by dish bandwidth (about 1,200 kbps per PFLOP assumed). Unverified.
- Prices and listings are from ticks 3,395 to 3,448 and compute has only fallen so far.
- Time per launch cycle. The table assumes 500 ticks (21 minutes) between launches.
- Considered and not recommended now: booster-landing software ($9k to $35k) saves up to 62% of the
  first-stage rebuild but means swapping a proven ascent program; rideshare ($26,000/t, 20 t minimum)
  costs more than our own launch.

## 9. One thing in our own code that would block this

PR 111 adds swarm spend caps ($700k revenue assets, $400k launch per match). Four launches need
about $2.0M and $530k. The caps are not deployed yet; raise them before deploying if you approve this plan.
