# 05 — Action 3: Agent Swarm on the Harness (target: 11:45 → 14:15 freeze)

**Outcome:** a swarm of specialist Claude Fable 5.2 agents plus deterministic playbooks that runs the company **unattended**. The objective is **max NEV**, with a **campaign ladder** that pushes our reach outward without gambling NEV away.

## 1. Company strategy the swarm executes (P4 + P3 own the numbers; the Strategist adapts them live)

**Objective function:** maximize NEV at match end (and at 15:00 / 16:30 snapshots). Hard constraint: never risk more than the Strategist's `risk_appetite` share of NEV on a single unqualified event.

**Campaign ladder ("go as far as possible"). Each rung must pay for itself or unlock the next:**

| Rung | Milestone | Why it matters for NEV | Prerequisites |
|------|-----------|------------------------|---------------|
| R1 | **First orbit** with the Starter Lifter (target ≤ 11:30) | Unlocks **$2.5M** credit line; proves flight software; prerequisite for everything | ascent program qualified (lint → sweep → HITL) |
| R2 | **Booster recovery** | **−62%** S1 rebuild cost; recovered boosters count in NEV | `booster_landing` program; S1 fuel reserve > 0.1 t |
| R3 | **First per-tick revenue asset** in orbit (orbital compute and/or power beaming; P4 picks using catalog module data) | Revenue accrues **every tick**, so earlier is better. Active off-Earth infra is appraised at **1.10×** | packed kit + `step_site` FDIR qualified on autonomy stand + launch |
| R4 | **Services with no physical risk:** license our qualified ascent code (`software_license`), launch rideshare, pad tariffs | Many teams will struggle without auto-SECO. Pure margin | R1 success, `publish_service_listing` |
| R5 | **GEO** (beaming coupling 1.00, 96–99.5% sunlit) via LEO→GEO transfer | Best beamed-power yield | Lambert `tof_hours`, enough Δv in the upper stage / tug |
| R6 | **Deep-space pathfinder** (small probe on the next Lambert window: Moon → Mars → belt → Jupiter) | "The swarm that gets the furthest wins". Broadcast moment. Keep it cheap | porkchop solver, vehicle sizing, transit Δv |
| R7 | **Lunar orbit / surface** (relay, water ice → propellant depot) | Depot fuel sales, survey intel; very far-reaching | powered descent, `step_site` for 14-day nights, comms relay |
| R8 | Zero-g manufacturing with reentry return (stretch) | $137k–$242k/t exports | reentry program + heatshield |

**Standing economic rules (P4 encodes these in the budget validator):** keep a cash reserve floor; draw credit only for revenue-generating capex with payback well inside the remaining ticks (2% fee + 0.015%/tick); repay idle debt; insure new vehicles when p(RUD) > ~18%; never pay DSN overage; batch fuel buys to limit AMM impact; prefer selling exports early before world supply drives prices down.

## 2. Roster

| Agent | Effort | Triggers (02 §8) | Tools | May propose | Co-owner |
|-------|--------|------------------|-------|-------------|----------|
| **Strategist (CEO)** | high | heartbeat 120 s; milestone; alarm (NEV drop, cash floor) | `get_state`, `nev_breakdown`, `business_case`, leaderboard, lessons | **directives** (ladder focus, budget envelopes per business line, risk appetite, reserve floor, credit stance, `next_frontier`), mission starts, credit draw/repay | P4 |
| **Mission Planner** | high | `next_frontier` changed; mission needs a plan; window approaching | `porkchop`, `node_state`, `dv_budget`, `size_vehicle`, `business_case`, catalog | `design_parametric_vehicle`, mission specs (kind + params + departure tick + `tof_hours`), `build_assembly` (packed kits) | P3 |
| **Flight Engineer** | high (xhigh only if measured better) | `flight_playback` failure; program needed for (blueprint, phase); twin/live divergence | `get_flight`, `list_failures`, `simulate_flight`, `lint_vm`, `get_program`, `save_program_draft`, lessons | program drafts → qualification proposals (HITL $2k) → upload/bind proposals | **P3** |
| **Trader / BD** | medium | RFP open/deadline; `dm_received`; consortium posts; heartbeat 60 s; fills | `rfp_bid`, `export_price`, `spot_cost`, market snapshots, `business_case` | `submit_rfp_bid`, orders, listings (software licence, rideshare), tariffs, P2P contracts, `send_comms` | **P4** |
| **FDIR Analyst** | medium | `event` warning/critical; vitals out of envelope; autonomy-stand failures | assembly history, `get_program` (step_site), lessons | `repair_assembly`, `set_policy`, `step_site` patches + autonomy qualification ($750) | P3 (+P2 data) |
| *Prospector (stretch)* | medium | `recon_geoscan`, `assay_discovery` | geoscan views | `scan_surface_swathe`, site ranking memo | P3 |

**Deterministic playbooks (no LLM; they keep running if Claude is unavailable):**
`first_orbit` · `refuel_and_relaunch` · `booster_recovery` · `kit_deploy` · `cash_guard` (reserve floor, repay idle credit) · `order_requoter` · `rfp_autobid` (rule-based fallback) · `stream_watchdog` · onboard `site_fdir` everywhere.

## 3. How agents coordinate (no agent-to-agent chat)

1. **Directives → envelopes.** The Strategist writes `directives(scope='budget')`, e.g. `{"revenue_assets": 1.6e6, "exploration": 4e5, "qualification": 6e4, "rfps": 3e5, "reserve_floor": 6e5}`. P4's budget validator rejects any proposal that would exceed its envelope.
2. **Missions own assets.** A mission takes `resource_locks` (`asm:…`, `pad:…`, `program:…`). Proposals that touch a locked resource from another mission are rejected.
3. **Priority:** safety reflexes > running missions > new missions > market activity. The gate applies priority deterministically when tick caps (64 actions, 4 launches) bind.
4. **Feedback:** gate verdicts return to the proposing agent inside the same task. Outcomes (receipts, failures) arrive as new triggers. Post-mortems become `lessons` that every agent reads by tag.
5. **Humans:** `needs_human` proposals appear on the dashboard; `gs approve/reject`. Humans may also write directives.

## 4. Prompt skeletons (keep them short. Fable 5.2 does worse with over-prescriptive prompts; facts come from tools)

- **Strategist:** "You are the CEO of ButtonsMissing, an autonomous company in a shared, real-physics space simulation (1 tick = 8.64 h, 1 tick per real second). You maximize Net Economic Value at match end: [formula]. You also extend our reach outward when it pays. You set *directives* (focus, budgets, risk appetite). You do not micromanage actions. Read state and economics through tools; never guess numbers. Explain each directive in ≤ 3 sentences with the numbers that justify it."
- **Flight Engineer:** "You write onboard flight software for a deterministic Python-subset VM [grammar digest]. There is no auto-SECO and no default retrograde; telemetry is raw [key digest]. When a flight fails, reproduce it with `simulate_flight`, find the root cause, patch minimally, and keep the program within VM budgets. A program only goes to the HITL stand after it passes 100% of the local sweep. Record what you learned with `write_lesson`."
- **Mission Planner:** "You turn the Strategist's frontier into flyable missions. You choose vehicles, payload kits, departure ticks and `tof_hours` using the physics tools, with ≥ 10% Δv margin. Every mission proposal carries a business case from `business_case`."
- **Trader/BD:** "You run markets, RFP bids, services and contracts within budget envelopes. Bid only on what we can deliver with qualified capabilities before the deadline. Price with `rfp_bid` and the demand curves; never sell below cost unless a directive says so."
- **FDIR Analyst:** "You keep off-Earth assets alive: thermal 245–335 K, cryo ullage < 285 kPa, `sel_latched` cleared, debris evasion. Prefer onboard reflexes (`step_site`) over ground commands, because of light lag and blackouts."

## 5. Rollout (dry-run first; go live only after ≥ 3 sensible dry-run proposals with no schema rejects)

| Time | Agent | Mode |
|------|-------|------|
| 11:45 | Strategist v0 (directives only) | dry-run → live 12:15 |
| 12:15 | Flight Engineer v0 (drafts + local sweeps; HITL needs human approval until 14:00) | live for $0 tools at 12:30 |
| 12:30 | Trader v0 (RFP bids + software-licence listing) | dry-run → live 13:00 |
| 13:00 | Mission Planner v0 (R5/R6 planning) | dry-run → live 13:30 |
| 13:30 | FDIR Analyst v0 (once the first off-Earth asset is active) | live |
| 14:15 | **Feature freeze.** Only prompt/threshold tuning and bug fixes | — |
| 14:55 | Switch `AUTONOMY_MODE=unattended` | — |

## 6. Unattended mode (14:55 → end of finals)

- Gate auto-**rejects** anything that would need a human. No `weather_override`. No first flights of new blueprints. No credit draws. HITL ≤ 4 per hour. Hourly spend cap (P4 sets).
- Strategist heartbeat 180 s; critical triggers stay on; LLM cap unchanged.
- Auto-pause: if 3 failures (RUD / gate reject streak / revenue drop > 20%) happen within 100 ticks → `GATE_MODE=live_manual` (only playbooks run) and an alert in logs.
- Phone-accessible kill switch: `az containerapp update -n gs-core --set-env-vars GATE_MODE=paused` (P5 prepares a one-liner and a dashboard button).

## 7. KPIs on the dashboard

NEV and rank (time series) · revenue/tick by line · cash and debt · ladder rungs reached (furthest node) · proposals approved/rejected/needs_human per agent · LLM $/hour · HITL spend · flights (success rate) · assets by health.

## 8. Definition of done

- [ ] All five core agents run on the harness. Each has produced at least one live, approved proposal that led to a confirmed receipt.
- [ ] One full "self-healing" story is recorded: failure → Flight Engineer diagnosis → patch → local sweep → HITL → requalified → successful flight. This is the strongest judge demo.
- [ ] The system ran 30+ minutes with no human input before 15:00, with NEV non-decreasing (excluding planned capex).
- [ ] Unattended policy and kill switch tested once.
