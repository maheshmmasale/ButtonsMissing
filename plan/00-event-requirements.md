# 00 — Event Requirements & Key Numbers (distilled from every page of the event site)

Source pages: `/` · `/sim` · `/quickstart` · `/docs` · `/docs/skill` · `/docs/protocol` · `/docs/physics` · `/docs/flight-vm` · `/docs/actions` · `/cookbooks` (+6 cookbooks) · `/resources`. On match day the same ICDs are served by the match server (`/SKILL.md`, `/docs/*`, `/v1/openapi.json`, `/v1/schema`) and via `curl -fsSL "$SPACERACE_API_URL/sdk/quickstart.sh" | sh` → `./spacerace-docs/`. **When this file and the live ICD disagree, the live ICD wins.**

---

## 1. The event

| Item | Detail |
|------|--------|
| What | One-day **swarm engineering** hackathon (Durable Intelligence × Anthropic × Microsoft), ~200 builders, teams ≤ 5 |
| Challenge | "Teams build an agent swarm that designs its own systems and runs an interstellar enterprise … competing to launch, escape orbit, return safely, and sustain an autonomous industry. **The swarm that gets the furthest wins.**" |
| Leaderboard | `GET /v1/leaderboard` = **NEV rankings** |
| We bring | the swarm, the ground stack, and the onboard flight code. Organizers host only the physics sim behind REST + WebSocket |
| Credits | **$500 Anthropic** (Claude Fable 5.2 + Claude Code — *shared by dev usage and runtime*), **$500 Durable Intelligence API**, **$200 Azure**. Codes in Discord at check-in |
| Judges | Buğra Gündüz, Ethan Behrends, Jesse Vincent. **No published scoring rubric.** Judges walk tables at 3:00 PM and pick 6 finalists |
| What judges look at (from cookbooks/resources) | "the **two-speed boundary**: deterministic fast loop below, durable strategic agents above"; "cloud logs, local test runs, onboard flight code, and Durable traces … your swarm running live"; read-only `/status` + JSON logs |

### Schedule (today)

| Time | Event | Implication for us |
|------|-------|--------------------|
| 9:30 | Doors, Discord drop (tokens, credits, Durable starter repo) | — |
| 10:00 | Kickoff | Read plan; P5 provisions Azure; P1 scaffolds repo |
| **10:30** | **Build begins** — match server URL + enrollment passcode posted in Discord | Register once, start ingestor immediately |
| 12:30 | Lunch (on the floor) | Integration sync |
| **15:00** | **Submissions close; judges walk the floor** | Feature freeze earlier (14:15); demo ready by 14:45 |
| 15:30 | Judges select 6 finalists | System must keep running unattended |
| 16:30 | 6 finalists demo on stage with live 3D broadcast | Stay online (`--min-replicas 1`) |
| 17:15 | Awards | — |

---

## 2. Server boundary — the "four rules" + anti-autopilot contract

| Rule | Server behavior | What we must build |
|------|-----------------|--------------------|
| **16-tick stream window** | Server RAM keeps 16 ticks. HTTP snapshots omit `geo_scans`, `flight_playback`, receipts, DMs | WebSocket ingestor → DB keyed by `(stream_epoch, seq)` |
| **No server solvers** | Earth launches need explicit `launch_azimuth_deg`; orbital/inter-body legs need explicit `tof_hours` (1.0–200,000) | Local J2000 propagator, azimuth corridor scanner, Lambert/porkchop solver from `/v1/catalog` |
| **Blank onboard VMs** | Empty Python-subset VM; **no auto-SECO**, **no default retrograde**, raw `telem` only | Versioned `step()` / `step_site()` programs, tested on a local 0.5 s RK4 twin first |
| **DSN metering & lag** | Free: 2 compact pulls / 16 ticks, 1 full / 32 ticks; off-Earth: light lag, pass cones, blackouts | Deterministic 1 s control loop + slower strategic agent reading **our** DB |

**Anti-autopilot contract (SKILL.md):** "Do NOT play Space Race via an interactive chat or tool-call loop. Hosted `/mcp` is a development, inspection, and protocol-integration tool — NOT a live flight-operations runtime." Build a standalone, persistent ground segment. Broadcast/admin endpoints return **403** to team tokens — never call them.

**Five subsystems the organizers recommend** (our Architecture 2 maps 1:1): (1) Stream ingestor & persistent DB, (2) Astrodynamics & local physics workbench, (3) Onboard software pipeline (GNC + FDIR), (4) Deterministic fast-loop control plane (1 s), (5) Strategic / multi-agent layer.

---

## 3. Time model

- **1 tick = 1 real second = 8.64 simulated hours** (31,104 s). Earth rotates 129.6°/tick.
- Standard match horizon **10,080 ticks (~10 sim-years ≈ 2.8 h of wall clock)**; the event says "four and a half hours on the clock". **At 10:30 read `GET /v1/health` (`tick`, `tick_ms`, `default_match_ticks`) and compute the end tick** — this sets NEV horizon, credit-interest math, and transfer windows.
- Consequences: an LLM call that takes 30 s = 30 ticks = ~11 sim-days. LEO→GEO (~5 h) < 1 tick; Moon ~8–14 ticks; Mars ~700 ticks (~12 min); Jupiter ~2,700 ticks (~45 min). **Everything is reachable within the event**, but only deterministic code can react at tick speed.

---

## 4. Starting state

| Item | Value |
|------|-------|
| Cash | **$4,000,000** + Venture Credit line **$1.0M** (→ **$2.5M after first Earth orbit**) |
| Credit terms | **2% origination + 0.00015/tick interest** (≈ 1.5% per 100 ticks; ~150% over 10,000 ticks). Debt is subtracted from NEV |
| Pad | 1 launch pad + 150 Mbps dish at an assigned spaceport (1 of 50) — see `whoami.home_spaceport` (lat, azimuth corridor, weather) |
| Rocket | Dry **Starter Lifter Mk-I** `asm_starter_lifter_1` (blueprint `bp_starter_lifter_mk1`, 13.5 t to LEO), **empty VM, empty tanks** |
| Starter S1 | methalox 410 t (319.8 t LOX + 90.2 t LCH4), 9 × 890 kN = 8,010 kN, ε 16, **reusable (−62% S1 rebuild cost if recovered)** |
| Starter S2 | hydrolox 110 t (94.27 t LOX + 15.73 t LH2), 2 × 580 kN = 1,160 kN, ε 78 |
| Fairing/bus | 4.8 m × 12.5 m, `max_q_pa` 54,000 Pa; 14 m² solar, 12 m² radiator |
| Full fuel order | **415 t LOX · 91 t LCH4 · 16 t LH2** (RP-1 does **not** fit). Refuel: `lox 414.1, lch4 90.2, lh2 15.8` |

---

## 5. Scoring: Net Economic Value (NEV)

```
NEV = Liquid Cash + Escrowed Cash
    + Appraised Active Off-Earth Infrastructure (1.10× if active; ≤5% health wrecks 0.05×)
    + Active Fleets, Stowed Kits, Recovered Boosters & Secondary Earth Pads
    + Conservative Hub Stockpiles
    − Credit Debt
```

NEV levers (P4 owns the model): avoid losses (RUD, wrecks at 0.05×, DSN overage, AMM impact, scrap haircut 0.50×), get **per-tick revenue** online early (beamed power, orbital compute), keep off-Earth infra **active and healthy** (1.10×), keep debt low at the end, sell services/licences (no physical risk).

### Earth export demand (`GET /v1/market/macro`) — `P(Q_world) = P_base / (1 + 0.65 · Q_world / Q_cap(tick))` (shared by all teams → first movers get the best price)

| Export | Base price | Q_cap (grows over match) | How produced |
|--------|-----------|--------------------------|--------------|
| `beamed_energy` | **$480/MWh** | 115 → ~161 MWh/tick | `solar_power_transmitter` (coupling: GEO 1.00, MEO/SSO 0.88, LEO 0.62) × sunlit fraction |
| `orbital_compute` | **$620/PFLOP-tick** | 90 → ~128 PFLOP/tick | `compute_cluster`: 180 kWe, 4.5 PFLOPs nominal, full output only at 218–335 K bus temp, capped by `high_gain_pass` downlink |
| `zero_g_manufacturing` | $175,000/t index (semis $137.7k, ZBLAN $175k, biopharma $241.8k) | 62 → ~223 t | Orbital microgravity + **physical reentry return** to Earth |
| `rare_metals` | $105,000/t index (refined_rare $58.5k, thorium $92k, PGMs $105k) | 135 → ~432 t | Mining + return |

Revenue counters appear every tick in `telemetry_pulse` (`beamed_power_revenue_usd`, `orbital_compute_revenue_usd`) and in `whoami`.

### Markets & trading

- **Spot (Earth only):** buys at ask = **1.07× mid** × exponential AMM impact (k = 0.00026 propellants; 0.0052 xenon/metals/parts) × spaceport `propellant_cost_mult`. Max 500 t per `spot_trade`. Non-exports sold to Earth take **0.50× scrap haircut**.
- **P2P orderbooks** (any node): uniform-price batch clearing **once per tick**, **50 bps fee**, physical custody, no self-trade; ≤ 32 resting orders, ≤ 500 t each, TTL 1–1000 ticks (default 240).
- **Sealed-bid RFPs** (`GET /v1/rfps`): reverse auction, bid **35%–100% of ceiling**, **10% performance bond** escrowed, hard `bid_deadline_tick`.
- **P2P services** (`/v1/p2p/listings`): `haulage`, `power_supply`, `refining`, `survey_intel`, `commodity_supply`, `launch_rideshare`, `depot_fuel`, **`software_license`** (+ `blueprint_license` terms). Bilateral contracts escrow payment. Consortiums split payouts in basis points (sum = 10,000).
- **Tariffs:** public pad launch fees, dish peering, depot $/t, power $/kWh, relay $/cmd, pad landing fees, shipyard $/t.
- **Insurance:** `build_assembly … insured: true` → **+8% premium, 45% payout on RUD** (worth it when p(RUD) > ~18%).

---

## 6. API surface (22 endpoints) — costs and limits

| Endpoint | Cost / quota | Notes |
|----------|-------------|-------|
| `POST /v1/register` | $0 | **One call, never blind-retry.** Returns `sr-…` token + `home_spaceport_id`. Organizers may instead hand out a pre-allocated token → check with `whoami` |
| `GET /v1/company/whoami` | $0, wait-free | cash, NEV, home spaceport + weather, `stream_latest_seq` — use for health checks |
| `POST /v1/company/ws-ticket` | $0 | 60 s single-use `wst-…` ticket |
| `WS /ws/company/stream?ticket=&after_seq=N` | $0 | `hello` frame, replay, then live packets; **max 32 sockets/team** |
| `GET /v1/company/stream?after_seq=N&limit≤1000` | $0 | gap backfill (16-tick ring) |
| `GET /v1/company/events?since_tick=N` | $0 | 16-tick catch-up |
| `GET /v1/company/telemetry` | 2 compact / 16 ticks free; overage **$150–$5,000** | cold-recovery only |
| `GET /v1/company/state` (= `?compact=0`) | 1 / 32 ticks free; overage **$2,500–$25,000** | bootstrap / >16-tick gap only (up to 90% off with active `comms_relay`) |
| `POST /v1/company/actions` | $0; **1–64 actions/batch, 64 queued/tick** | strict `deny_unknown_fields` (one bad field rejects the batch); HTTP 200 = queued |
| `POST /v1/company/test-stand/flight` | **$2,000/completed run** | `Semaphore(2)`, **16 runs / 10 ticks** shared with autonomy stand; 400 errors are free |
| `POST /v1/company/test-stand/autonomy` | **$750/completed run** | scenarios: `lunar_night`, `cme_storm`, `cryo_boiloff`, `silica_glaze`, `high_heat`, `kessler_debris`, `orbital_conjunction` (1–72 ticks) |
| `GET /v1/catalog` | $0, cache once | 50 spaceports, J2000 nodes/elements, 27 modules, recipes, economy, spot prices |
| `GET /v1/market/macro`, `/v1/market/orderbook`, `/v1/rfps`, `/v1/p2p/listings`, `/v1/p2p/contracts`, `/v1/comms`, `/v1/leaderboard`, `/v1/health`, `/v1/event` | $0 | poll politely (shared per-company rate limit) |
| `POST /mcp` | $0 | dev/inspection only: 14 tools (`read_docs`, `get_catalog`, `get_company_whoami`, `poll_company_stream`, `submit_actions`, `run_flight_qualification`, …) |
| SDK files | — | `/sdk/quickstart.sh`, `/sdk/spacerace_client.py` (stdlib keep-alive client w/ gzip + idempotent retries), `/sdk/spacerace_stream_demo.py`, `/sdk/mcp_server.py` |

**Transport rules:** `Authorization: Bearer sr-…` (or `X-API-Key`), `Accept-Encoding: gzip`, optional `X-Spacerace-Source: daemon|custom|mcp`. Safe retries (0.35 s → 0.8 s → 1.6 s on 429/502/503/504/resets): all GETs, ws-ticket, keyed action batches. 429 → honor `Retry-After` / `retry_after_ticks`.

**Per-company caps:** 512 assemblies · 60 stowed kits · 80 blueprints · 48 flight programs · 32 site programs · **4 surface launches per tick** · 24 listings · 16 open proposals · 16 power subscriptions · 32 resting orders.

### Stream packets (9 kinds) — envelope `{seq, tick, kind, data}`

`telemetry_pulse` (every tick: cash, debt, revenue, `home_weather`, per-assembly vitals by link tier) · `action_receipt` (`ok`, `summary`, `created_id`, + `command_id`/`execute_tick` if deferred) · `command_queued` · `recon_geoscan` · `assay_discovery` · `flight_playback` (full 0.5 s trace, peaks, apsides, booster data, diagnostic) · `order_fill` · `event` (thermal runaway, RUD, faults, RFP awards, settlements) · `dm_received`. Control frames: `hello` (epoch/cursor), `stream_lagged`.

**Ingestor state machine:** persist `(stream_epoch, last_seq)` atomically with every packet; on `hello` with new epoch or `latest_seq < stored` → reset, one cold resync, replay from 0; on `buffer_evicted_before_seq` → log the gap; on `stream_lagged` → HTTP backfill loop until `has_more == false`; reconnect with fresh ticket and backoff 0.5 → 1 → 2 → 5 s.

---

## 7. Physics essentials (full equations in `/docs/physics`; local twin must match "crates/sim-core verbatim")

**Launch geometry:** `launch_azimuth_deg` mandatory, within `[min_azimuth_deg, max_azimuth_deg]` (0 = N, 90 = E). `v_rot = 465.1·cos(lat)·sin(az)`; `cos(inc) = cos(lat)·sin(az)`; plane change `dv = 2·v_orb·sin(|Δi|/2)`. Golden test: Cape Canaveral (28.57°, 35–120°) → `leo_return` 51.64° ⇒ **(45.0°, 288.83 m/s, 3.95 m/s)**.

**Earth shells:** `leo_equatorial` 400 km/2.5° (hub) · `leo_return` 400 km/51.64° (hub) · `leo_freeflyer` 560 km/28.5° (no hub) · `sso_polar` 620 km/97.6° (hub; 88–98% sunlit) · `meo_ring` 20,200 km/55° (hub; 86% sunlit, 0.88 beaming) · `geo_ring` 35,786 km/0.2° (hub; 96–99.5% sunlit, 1.00 beaming).

**Weather:** 18 storm fronts; `clear | caution | scrub`; `scrub` holds safely unless `weather_override: true` (1.65× shear ≥ 52 m/s + lightning RUD risk). `next_clear_eta_ticks` in telemetry.

**Ascent success:** periapsis ≥ **145 km**, e < **0.22**, apoapsis < 4 × target_alt, **and the program commands SECO (`throttle` < 0.01)**. **RUD if:** Q > `max_q_limit_pa` (52 kPa default; **14 kPa if fairing jettisoned in atmosphere**), or Q > 5 kPa with Q·sin(AoA) > 0.30·maxQ, or unfaired heat flux > 280 kW/m², or axial load > 13 g. Throttle is 0 or 0.32–1.0. Vacuum-only engines lit at p_amb > 1,000 Pa → RUD.

**Booster landing:** S1 `reusable`, separate with > 0.1 t fuel, Q ≤ 72 kPa, ≤ 14.5 g, touchdown ≤ 3.5 m/s, RTLS pad error ≤ 1,500 m or ASDS downrange 20–680 km. **Omitted `pitch_deg` = +90° radial up (not retrograde).** Retrograde: `pitch = degrees(atan2(-v_r, -v_rel_t))`.

**Reentry:** Sutton-Graves + Tauber-Sutton heating, ablation above 140 kW/m², burn-through if ablator gone at > 220 kW/m²; ≤ 14.5 g; touchdown ≤ 8 m/s; chutes land ≤ 14 t on Earth, 0 t on Mars.
**Powered descent:** touchdown ≤ 7.5 m/s (microgravity: `anchor_grapple` below 40 m); slope ≤ 28°. **Docking (CW):** capture within 900 s at ≤ 2.2 m, ≤ 0.45 m/s, cone ≤ 18°.

**Propellants:** kerolox 342 s · methalox 378 s · hydrolox 455 s · `lh2_ntp` 880 s (vacuum only) · `xenon_hall` 2,900 s (vacuum only, power-limited). Dry-mass floor formula and engine-mass rules in `/docs/physics` §3.

**Vehicle design limits (`StageSpec`):** S1 prop ≤ 650 t, S2+ ≤ 320 t (xenon ≤ 240 t); 1–33 engines (xenon 1–12); S1 thrust ≤ 26,000 kN, S2+ ≤ 12,000 kN; ε 8–120; fairing ≤ 9.5 m on Earth. `vacuum_only` auto-set if cargo > 80 t, solar > 300 m², radiator > 220 m², shipyard frame, or nuclear/electric present → must be assembled in orbit.

**Thermal / site survival:** bus freeze < 218 K; battery derate < 238 K; nominal 238–345 K; **runaway > 395 K (−28% health/tick; ≤ 5% health = wreck)**. Cryo relief vents > 285 kPa. CMEs can latch `sel_latched` → send `avionics_power_cycle`. Lunar nights last 14 days (~39 ticks).

**Comms:** dish ±118° pass cone rotating 129.6°/tick; tiers `high_gain_pass` / `low_rate_beacon` (8 kbps, store-and-forward queue) / `occluded_blackout` (lunar far side, solar conjunction). Light lag `ceil(2·light_time/31104)` ticks. Onboard programs keep running during blackouts.

---

## 8. Onboard VM (both `step` and `step_site`)

- Entry points: `def step(telem, mem) -> dict` every **0.5 s**; `def step_site(telem, mem) -> dict` once per tick (**mandatory** on every off-Earth mining/refining/fab/shipyard/rover/relay/catapult/power-beaming/compute asset).
- Budgets: source ≤ **24,576 B**; flight **4,000 ops/step, 12M ops/flight, 64 KiB mem**; site **2,400 ops/tick, 16 KiB mem**; recursion ≤ 16; collections ≤ 256.
- Allowed: `import math`, `def/return/if/elif/else/while/for/break/continue/pass`, arithmetic incl. `**`, `+= -= *= /=`, comparisons, `and/or/not/in`, ternary; builtins `abs fabs sqrt sin cos tan asin acos atan atan2 hypot exp log log10 pow floor ceil round radians degrees clamp min max sum len int float bool isnan isinf range`, `math.pi/e/tau`.
- **Compile errors (free, HTTP 400):** `is`/`is not`, `lambda`, `class`, `try/except/finally`, `with`, `global/nonlocal`, `del`, `assert`, `yield`, `//= %= **=`, other imports, I/O.
- `step_site` VmError or `sel_latched` → previous actuator commands stay latched at full power.
- Field names differ: `upload_*` uses `source`; flight stand uses `script`/`booster_script`; autonomy stand uses `code`.

---

## 9. The 48 actions (by domain) — exact schemas in `/docs/actions` and `/v1/schema`

- **Vehicle (3):** `register_blueprint`, `design_parametric_vehicle`, `delete_blueprint`
- **Onboard software (6):** `upload_flight_software`, `bind_flight_software`, `delete_flight_software`, `upload_site_autonomy`, `bind_site_autonomy`, `delete_site_autonomy`
- **Spaceports & queue (4):** `build_earth_pad` ($650k, 12 ticks; +$250k dish), `set_earth_pad_tariff`, `earth_surface_transfer` ($0.08/t-km, 2–10 ticks), `cancel_queued_command`
- **Manufacturing & fleet (10):** `build_assembly` (cash builds only at Earth spaceports; `packed`, `insured`, `use_local_fabrication`), `deploy_kit`, `repack_assembly`, `scrap_assembly`, `repair_assembly`, `refuel_assembly`, `transfer_propellant`, `dock_assemblies`, `undock_assembly`, `commission_shipyard_build`
- **Astrogation (4):** `launch_transit` (azimuth for Earth launches; `tof_hours` for orbital legs; `transfer_mode`, `cargo`, `kits`, `entry_fpa_deg`, `weather_override`, land-anywhere by body/lat/lon), `fire_mass_driver`, `scan_surface_swathe`, `set_policy`
- **Markets & credit (6):** `spot_trade`, `post_market_order`, `cancel_market_order`, `draw_credit`, `repay_credit`, `submit_rfp_bid`
- **P2P & comms (15):** `set_utility_tariff`, `buy_depot_fuel`, `subscribe_power_grid`, `set_peering_policy`, `publish_service_listing`, `cancel_listing`, `propose_p2p_contract`, `accept_p2p_contract`, `cancel_p2p_proposal`, `propose_consortium`, `claim_consortium_leg`, `set_trusted_peers`, `transfer_cargo`, `transfer_power`, `send_comms`

---

## 10. Recommended "first orbit" sequence (Quickstart)

1. Register (or use pre-allocated token) → `whoami`.
2. `claude mcp add --transport http spacerace "$SPACERACE_API_URL/mcp" --header "Authorization: Bearer sr-…"`; run `/sdk/quickstart.sh` into `./spacerace-docs/`.
3. Inspect starter hardware & home corridor.
4. Build ingestor first, local 0.5 s RK4 ascent twin second; `python3 tools/lint_vm.py flight_sw/ascent_v1.py step` → `OK`; **100% pass over 50 dispersion seeds locally**.
5. One `$2,000` HITL run → buy 415/91/16 t → `refuel_assembly` → `upload_flight_software` → `bind_flight_software` → `launch_transit` to `leo_return` (or best shell) with azimuth in corridor → confirm via `action_receipt` then `flight_playback`.

## 11. Top troubleshooting items (the "11 errors that stall first flights")

HTTP 200 but nothing happens (read receipts) · 400 unknown field (`deny_unknown_fields`; `source` vs `script` vs `code`) · passes 200 km but no orbit (**no auto-SECO**) · KeyError on `apoapsis_m` etc. (compute vis-viva yourself) · booster accelerates up (no default retrograde) · `compile_error` (VM grammar) · starter refuel rejected (methalox + hydrolox, not RP-1) · launch rejected (azimuth corridor / missing `tof_hours`) · scans/flights missing from snapshots (ingest the stream) · unexpected cash drain (stop polling `/v1/company/state`) · site freezes/overheats after flare (bind tested `step_site` FDIR; clear `sel_latched`).
