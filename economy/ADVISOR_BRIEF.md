# CFO advisor brief: team ButtonsMissing (Space Race sim)
Data as of tick 1710, 12:11 PST, 12 Dec. Tags: MEASURED (our recorded data/code), SPEC (hackathon docs), INFERRED.
Score = net economic value (NEV). Judging 3:00 PM PST. No secrets in this file.

## 1. Current state
- Clock: tick 1710 at 12:10:59 PST; 2.50 s/tick (MEASURED). 3 PM is about tick 5,766; match end tick 10,080 (SPEC), about 6 PM.
- Cash $3,758,189; debt $0 (MEASURED, tick 1708). NEV $3,889,307 (MEASURED whoami, tick 1705).
- NEV parts (MEASURED leaderboard row, tick 1693): cash 3,758,705 + fleet_value 145,971 + inventory 238 = 3,904,914. No escrow, infrastructure, pads or debt.
- Rank 36 of 52 (MEASURED, tick 1693). Was 31 at best (tick 743).
- dsn_downlink_cost: $96,418. Flat at $95,441 from tick 841 to 1668, NOT flat since the launch (+$977; cash drops about $250 every 4 ticks) (MEASURED).
- Home spaceport earth_pacific_sea_alpha: clearance clear, lightning 0.0, wind shear 7.1 m/s, cloud 0.06 (MEASURED). Propellant x1.22, manufacturing x1.25, azimuth 0-180 deg.
- WE LAUNCHED at tick 1682 (12:09:50). Starter Lifter reached leo_equatorial, 267 x 283 km, payload 0.0 t, 23 t fuel left (MEASURED).
- ROCKET IS DYING IN ORBIT (MEASURED): health 1.00 -> 0.80 in 26 ticks; bus temp 278 -> 331 K, rising about 2 K/tick. Open faults:
  cryo_ullage (hint: raise cryocooler_kw), coolant_loop (hint: coolant_loop=2), avionics_seu (hint: edac_scrub in step_site).
  SPEC: throttle at 345 K, runaway above 395 K costs 28% health/tick, health <= 0.05 is a wreck booked at 0.05x.
  Latest (tick 1737, 12:12:08): health 0.57, bus 358 K, still accelerating. Assume it is a wreck (about $8k) unless told otherwise.
- Fleet value tracks health: 159,271 at 1.00, 145,971 at about 0.92 (MEASURED). No 1.10x bonus seen for being in orbit.

## 2. Why we had not launched, and the verdict now
- Until tick 1680 the only failing gate was "ascent flight software bound" (MEASURED: launch_decision said NO-GO for that alone at tick 1679).
- Fuel was bought at ticks 1616-1618 ($132,878 total) and loaded at 1632; a first refuel failed (522 t ordered, tank holds 520 t). Software uploaded 1680, bound 1681, orbit 1682.
- Weather, cash and corridor gates were all passing. No test-stand result is visible in our data (MISSING).
- Verdict now: NO-GO. Failing gates: "rocket on the pad" (it is in LEO) and "fuel loaded" (23 t of 522). There is no second rocket.
- The model assumed a compute-sat payload; the real launch carried none, so it earns nothing.

## 3. The 48 actions (SPEC /docs/actions). Code: E=astrokit/astrokit/economy.py, D=astrokit/ground_segment/daemon.py, W=astrokit/astrokit/wire.py, F=astrokit/flight_sw/; "live" = a receipt in our recording; "-" = no repo code
Vehicle
- register_blueprint: modular blueprint for stations/craft. -
- design_parametric_vehicle: custom rocket design. live (bm-cal-1, cost shown $135,883), sender not in repo
- delete_blueprint: free a slot. -
Flight and site software
- upload_flight_software: compile step() for a phase. F scripts, live
- bind_flight_software: attach program to assembly. live
- delete_flight_software. -
- upload_site_autonomy: compile step_site() (the fix path for the orbit faults, INFERRED). -
- bind_site_autonomy: attach it; mandatory for off-Earth industry. -
- delete_site_autonomy. -
Earth pads and queue
- build_earth_pad: $650,000, 12 ticks; +$250,000 dish. E
- set_earth_pad_tariff: sell pad/dish access. -
- earth_surface_transfer: $0.08 per tonne-km, 2-10 ticks. -
- cancel_queued_command. -
Build, fuel, lifecycle
- build_assembly: cash builds on Earth only, x manufacturing mult; insured +8%, pays 45%. E
- deploy_kit / repack_assembly: unpack or pack a payload kit. -
- scrap_assembly: break into metals + parts. -
- repair_assembly: $0 with co-located structural_parts, cash on Earth. -
- refuel_assembly: load propellant from node stock. D, live
- transfer_propellant: ship to ship. -
- dock_assemblies / undock_assembly: needs docking software. F docking.py only
- commission_shipyard_build: build at a rival shipyard for a fee. E
Flight and policy
- launch_transit: launch or transfer; needs azimuth (Earth) or tof_hours. D, E, W, live
- fire_mass_driver: bulk cargo, <= 25 t per shot. -
- scan_surface_swathe: mineral scan. -
- set_policy: duty cycle, recipe, power-beam target. -
Markets, credit, RFPs
- spot_trade: Earth market; buy at mid x 1.07 x size impact; sell exports. E, live
- post_market_order: orderbook, 0.5% fee, clears each tick. E
- cancel_market_order. -
- draw_credit: ceiling now $2.5M (orbit achieved); 2% fee + 0.015%/tick. W blocks it unless SPACERACE_ALLOW_CREDIT=1
- repay_credit. -
- submit_rfp_bid: sealed bid 35-100% of ceiling, 10% bond. E
Utilities, contracts, comms
- set_utility_tariff / set_peering_policy: price our depot, beamer, relay, pad. -
- buy_depot_fuel: refuel from a rival depot (could matter in LEO). -
- subscribe_power_grid: buy beamed power. -
- publish_service_listing / cancel_listing: sell haulage, power, etc. -
- propose_p2p_contract: escrowed bilateral deal. E
- accept_p2p_contract / cancel_p2p_proposal. -
- propose_consortium: shared RFP delivery. E
- claim_consortium_leg. -
- set_trusted_peers, transfer_cargo, transfer_power: direct transfers. -
- send_comms: public broadcast or DM. -
Summary: 6 kinds used live, 11 have any repo code, 31 unused. E is evaluation maths only; nothing in the repo sends market or contract actions.

## 4. Decision formula as built (two files, same formula, different inputs)
dNEV = P x value_if_success - (1-P) x value_lost_if_failure - cost + P x rev_per_tick x earning_ticks
economy/launch_decision.py (values at tick 1679, pre-launch):
- P = 0.50 GUESS. cost = $250,000 ESTIMATE (Ryan) + fuel shortfall $546.
- value_if_success = cost x 0.8 x 1.10 = $220,000 GUESS.
- value_lost_if_failure = fleet_value x 0.95 = $151,308 MEASURED x SPEC.
- rev_per_tick = $1,940 (4.5 PFLOPs x compute price) from ONE market sample at tick 830: stale.
- earning_ticks = ticks to 3 PM minus 5 (GUESS) = 4,081. Earnings term $7.9M dominates everything; result +$3.74M, break-even P 0.05.
- Gates: cash floor $1,000,000 GUESS; wind <= 20 m/s, lightning <= 0.10, cloud <= 0.60 all GUESS; azimuth 90 GUESS.
economy/decision.py: same shape, but value_lost = -(payload appraisal x 0.05) = -$10,000, i.e. it does not count the rocket as lost.
  The two files disagree on this; launch_decision.py is the conservative one. Also: Stage 1 = half of lifter build (GUESS),
  recovered booster booked at build x 0.8 (GUESS), 5 landing test runs (GUESS), wait default 120 ticks (GUESS).
Confirmed by receipts (MEASURED): Earth buy price = hub mid x 1.07 x average size impact (LOX $194/t, LCH4 $436/t, LH2 $806/t match to the dollar).
Catalog constants (MEASURED): salvage_value_factor 0.8, inventory_liquidation_factor 0.85, earth_import_markup 1.25, max_credit_line 1,000,000.

## 5. Data available
- Our recorder (running, last packet 0 s old): telemetry_pulse every tick (cash, debt, revenue counters, weather, per-assembly node, fuel total, health, fault flag, bus temp);
  action receipts, events, flight_playback; whoami every 15 s (cash, NEV, off-Earth value); our own leaderboard row every 60 s (28 score fields incl. NEV parts);
  catalog once (tick 432: 63 hubs of spot prices, modules, spaceports, constants).
- Holes: nothing before tick 416; 29 packets lost around tick 700; stream restarted (epoch 6 -> 7), early epoch-7 packets evicted.
- Edward's pipeline (ground-segment service on Azure): /status, /ranks (all teams), /query/telemetry, /query/receipts, /query/flights, /query/packets, /missions, /directives.
  Not read here: GROUND_SEGMENT_URL is unset on this machine, so its freshness is unknown.
- Missing: fuel split by propellant, node inventories, other teams' scores, RFP list, orderbook, listings, contracts, test-stand results,
  market prices after tick 830, per-subsystem state behind the faults.

## 6. Market snapshot
- Open RFPs: none recorded (we do not poll /v1/rfps). Orderbook: none recorded. Fills: none yet. DMs: none yet.
- Earth demand, single sample at tick 830 (MEASURED, stale): compute $441/PFLOP-tick, 63% of capacity used, world supply 58 PFLOP/tick;
  beamed power $461/MWh, 6% used; rare metals $105,000/t and zero-g goods $175,000/t, both 0% used.
- Home hub mids at tick 432 (MEASURED): LOX 171, LCH4 403, LH2 752, metals 1,641, structural_parts 4,462, avionics 37,500 USD/t.

## 7. Top 5 open questions
1. Can the orbiting lifter be saved in the next minute or two (site autonomy program for cryocooler, coolant loop, EDAC), and is it worth saving with no payload and 23 t of fuel?
2. What is the cheapest path to first revenue now: new lifter (about $199k, INFERRED from fleet value / 0.8) plus compute sat ($250k build, unverified), or something that needs no launch (RFPs, listings)?
3. What is charging about $250 every 4 ticks since the launch, and does it stop if the rocket dies?
4. Which NEV counts: at 3:00 PM (tick ~5,766) or at match end (tick 10,080)? Every revenue estimate above assumes 3 PM.
5. What is the compute price today? Our only sample is 880 ticks old and 8 more teams have joined (44 -> 52).
