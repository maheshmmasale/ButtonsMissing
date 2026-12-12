# 06 — Timeline & Milestones (Saturday Dec 12, 2026)

Sync points are **5-minute stand-ups at the table**: what's done, what's blocked, any contract change. Go/no-go calls are made by the person named.

## Master timeline

| Time | P1 Agents | P2 Data/Durability | P3 Physics/GNC | P4 Economics | P5 Infra/Azure | Gate / milestone |
|------|-----------|--------------------|----------------|--------------|----------------|------------------|
| **10:05–10:30** | Action 1 repo skeleton + CLAUDE.md (03 §3 prompt) | Write shadow ingestor + DB migration 001 + client (retry, idempotency) | Port cookbook `lint_vm`, vis-viva, azimuth, RK4 twin skeleton; golden tests | NEV formula model + spreadsheet-in-code for unit economics; read macro/market rules | Provision ACR, Postgres, Container Apps env; Dockerfile; hello `/status` | — |
| **10:30** | **Kickoff huddle (5 min):** register (one person), token shared, Durable starter, $500 split, home spaceport read aloud | | | | | **M0 registered** |
| 10:30–10:50 | Finish scaffold; MCP connected for all | **Shadow ingestor live (10:31)**; core ingestor → Postgres | `/v1/catalog` cached; best azimuth for home port → each shell | Snapshot macro/RFP/listings/leaderboard; read `default_match_ticks` | Deploy hello `gs-core`; DB roles; secrets | **M0.5 stream captured** |
| 10:50–11:30 | Harness runtime + budget governor (dry-run) | Projections, `WorldView`, gate core (schema/caps/idempotency), dispatcher, intents ledger | **Ascent v1**: local RK4 sweep 50+ seeds 100% → **one HITL** ($2k) | Fuel purchase plan (AMM impact), cash/credit policy, first business-case ranking (R3 options) | Real `gs-core` image (ingestor + gate) deployed; logs to Log Analytics | 11:00 stand-up |
| **11:15–11:35** | — | Gate `live_manual` for first launch | **Go/no-go for first launch (P3)** | Approve fuel buy | Watch logs | **M1 FIRST ORBIT** (target ≤ 11:30) |
| 11:30–12:30 | Event router; Strategist v0; Flight Engineer v0 (replay of HITL/flight traces) | Mission engine + 1 s daemon; `first_orbit` and `refuel_and_relaunch` playbooks; Durable adapter (or Postgres fallback) | `booster_landing` v1 (sweep → HITL with `booster_script`); safety validator v1; qualification pipeline + registry | Budget validator v1; R3 asset business case → **pick revenue asset**; software-licence listing draft | `gs-brains` deployed; `/status` real data; dashboard v0 (NEV, missions, decision log) | 11:30 go/no-go, **12:30 lunch sync (integration)** |
| 12:30–13:30 | Harness DoD (event → agent → gate → receipt); Trader v0; Strategist live | Decision trace view; watchdogs; chaos test (kill `gs-core`, verify resume) | Vehicle sizing + Lambert/porkchop (LEO→GEO, Moon, Mars window); `step_site` FDIR v1 + autonomy stand (4 scenarios) | RFP bidder v1; credit policy; NEV projection; R3 kit build + launch decision | Deploy pipeline one-command; budget/cost monitor; kill switch button | **M2 booster recovered**, **M3 revenue asset launched** |
| 13:30–14:15 | Mission Planner v0; FDIR Analyst v0; eval/replay; prompt tuning | Durable traces surfaced; backfill/epoch tests | R5/R6 mission specs; red-team seeds; twin calibration vs live traces | Services live (licence, rideshare, tariffs); consortium/RFP opportunities | Load/uptime checks; alerting; DB backup | 13:30 stand-up; **M4 services**, **M5 GEO / M6 pathfinder** launched if ready |
| **14:15** | **FEATURE FREEZE.** Only bug fixes, thresholds, prompts | | | | | 14:15 stand-up |
| 14:15–14:45 | Demo script + decision-log walkthrough | Verify zero gaps in `(epoch, seq)` since 10:31 | Prepare flight-code + qualification evidence | Prepare NEV story + numbers | Final deploy; pin replicas; screen layout | — |
| **14:45** | **Demo dry run (10 min)**, see [07](07-risks-and-judging.md) | | | | | — |
| **14:55** | `AUTONOMY_MODE=unattended` | | | | | system runs itself |
| **15:00–15:30** | **Judges at the table** | | | | | — |
| 15:30–17:15 | Monitor only (phones): kill switch ready; no deploys unless broken | | | | | finals 16:30 |

## Milestone gates (who calls them)

| ID | Milestone | Owner of go/no-go | Criteria |
|----|-----------|-------------------|----------|
| M0 | Registered, token shared, MCP connected | P1 | `whoami` OK on 5 laptops |
| M0.5 | Stream captured | P2 | shadow + core ingestors both growing; seq gap = 0 |
| **M1** | **First orbit** | **P3** | ascent program SHA qualified (lint ✓, ≥ 50-seed sweep 100% incl. live wind shear, HITL `orbit_achieved` at actual payload/azimuth/spaceport); weather `clear`; fuel loaded per receipt; gate `live_manual` + human approve |
| M2 | Booster recovered | P3 | `flight_playback.booster_recovered = true` |
| M3 | Revenue asset operating | P4 | revenue counter increasing in `telemetry_pulse` |
| M4 | Services listed | P4 | listing visible in `/v1/p2p/listings` |
| M5/M6 | GEO / deep-space pathfinder departed | P3 + P4 | Δv margin ≥ 10%, business case approved by the Strategist or a human |
| Harness DoD | event → agent → gate → receipt | P1 + P2 | `gs trace` full chain |
| Freeze | 14:15 | P1 | all `main` builds green; deployed SHA recorded |

## If we fall behind (descoping order)

1. Drop Prospector/Diplomat (already stretch).
2. Mission Planner becomes deterministic (P3 functions called by playbooks; no LLM).
3. Durable Intelligence adapter → Postgres-only state machines (keep the interface).
4. GEO/deep-space → stay in LEO/SSO with services + revenue asset + RFPs.
5. **Never descope:** ingestor, gate, qualification pipeline, `/status`, decision log.
