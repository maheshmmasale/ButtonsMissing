# 01 — Architecture 2: Two-Speed Blackboard Swarm

![Architecture 2](diagrams/architecture-2-two-speed-blackboard.png)

*Architecture 2 builds on Architecture 1, "Supervisor Orchestrator + Specialists" ([diagram](diagrams/architecture-1-supervisor-orchestrator.png)), from the team Google Doc.*

## 1. What Architecture 1 gets right (we keep all of it)

| Architecture 1 idea | Why it is right for this sim |
|---------------------|------------------------------|
| **Ingestor + Ledger as source of truth** ("16-tick problem solved") | The server forgets after 16 ticks. Our DB is the only full history |
| **Single-writer gate** (budget, safety, duplicates) | One place enforces idempotency, `deny_unknown_fields`, per-tick caps and budgets. This prevents double-spends and conflicting commands |
| **Event-driven LLM** (crash / RFP / milestone + 60 s heartbeat, stateless calls, cached specs, budget guardrails) | Matches the organizers' hybrid-swarm cookbook. Keeps Claude spend bounded |
| **Specialists** (Physics/GNC, Economy, Ops/Recovery, Infra) | Matches our five-person split |
| *Code flies. LLMs strategize. Telemetry decides.* | Exactly the anti-autopilot contract |

## 2. Gaps in Architecture 1 that Architecture 2 closes

| # | Gap | Risk if left | Architecture 2 fix |
|---|-----|--------------|--------------------|
| G1 | **No explicit 1 s deterministic fast loop.** It is hidden inside the "Infra: daemon" box | Judges explicitly inspect the *two-speed boundary*. Weather holds, launch windows, refuels and receipts need tick-level reactions that an LLM cannot give | **Fast Loop** is a first-class layer: durable mission state machines advanced every tick, with no LLM involved |
| G2 | **Orchestrator is a router and a single point of failure.** Every specialist call goes through one Fable call | One slow or failed LLM call stalls everything. It also adds latency, at 1 tick per second | **Deterministic Event Router** dispatches crash → Flight Engineer, RFP → Trader, fault → FDIR directly. The orchestrator becomes a **Strategist** that sets *directives and budgets*; it does not route |
| G3 | **Proposals are untyped.** | Agents emit invalid JSON (`deny_unknown_fields` rejects the whole batch) or unsafe plans | A **typed Proposal contract** (preconditions, expected ΔNEV, risk, cost, verification packet) is validated by the gate. Specialists can only *propose* |
| G4 | **No hard path for validating agent-written flight code** | An agent "fix" crashes a $1M+ rocket | **Flight Software Qualification Pipeline** (lint → local RK4 sweep → HITL → registry). The gate refuses to bind or launch any program SHA that is not qualified for that blueprint, phase, spaceport and payload |
| G5 | **Physics and economics live only inside LLM prompts** | Agents hallucinate Δv, prices or NEV | **Truth Engines**: deterministic physics and economics libraries ($0, pure functions). Agents call them as tools, and the gate validators call the *same* code |
| G6 | **No coordination substrate between specialists** | Two agents claim the same rocket, or spend the same cash | **Blackboard** (tables in our Postgres): directives, proposals, verdicts, missions, locks, lessons. Agents never talk to each other directly. Every interaction is a row, which makes it auditable for judges |
| G7 | **No degradation story** | LLM credits run out at 2 PM, or Azure restarts and history is lost | Fast loop keeps flying approved missions without LLMs. A shadow ingestor on a laptop keeps the raw stream. Kill switch and dry-run modes |
| G8 | **No unattended mode after 3 PM** | Humans leave the table; NEV still counts through finals | **Autonomy policy**: stricter gate thresholds, no new-blueprint launches, hourly spend caps, automatic pause on anomaly streaks |
| G9 | **No human-in-the-loop channel** | Risky first launch or big spend goes out unreviewed | Gate verdict `needs_human` → `gs approve <id>` or a dashboard button (thresholds set by P4) |

## 3. Layers and owners

| Layer | Components | Speed | Owner |
|-------|-----------|-------|-------|
| **Match server** (external) | WS stream (16-tick ring), REST actions, HITL stands, catalog / markets / RFPs | 1 tick/s | organizers |
| **L1 Data Spine** | Ingestor (WS + ticket + epoch reset + backfill) → **Ledger** (Postgres: raw packets + projections), public pollers (macro, orderbook, RFPs, listings, comms, leaderboard), catalog cache, **shadow ingestor** (laptop SQLite) | continuous | **P2** |
| **L2 Deterministic Core (fast loop)** | Mission engine (durable state machines; Durable Intelligence API adapter with Postgres fallback), 1 s daemon (weather holds, refuel, launch at window, receipt reconciliation, re-quotes, watchdogs), **Single-Writer Gate**, Dispatcher | 1 s | **P2** (validators from P3/P4, kill switch from P5) |
| **L3 Truth Engines** (tools, $0) | **Physics workbench**: azimuth/plane change, J2000 Kepler, Lambert/porkchop, Δv budgets, vehicle sizing, 0.5 s RK4 twin, VM lint/runner, dispersion sweeps, HITL runner, program registry. **Economics engine**: NEV model, unit economics, demand-curve pricing, RFP bid pricing, credit policy, budget envelopes | on call | **P3** / **P4** |
| **L4 Agent Harness** | Event router, agent runtime (Claude Fable 5.2, tool registry, prompt caching, budgets, refusal fallback), proposal tool, team MCP server over the DB, decision log, replay and eval | event-driven | **P1** |
| **L5 Swarm** (slow loop, 15–120 s) | Strategist (CEO) · Flight Engineer · Mission Planner · Trader/BD · FDIR Analyst (+ stretch: Prospector, Diplomat) | event-driven + heartbeat | **P1** with domain co-owners P3/P4/P2 |
| **Ops / Infra** | Azure Container Apps `gs-core` + `gs-brains` (1 replica each), Postgres Flexible Server, ACR, secrets, Log Analytics, `/status` + dashboard, kill switch, cost monitors | always on | **P5** |

## 4. The four loops

```mermaid
flowchart TB
  subgraph SIM["Match server (shared, 1 tick/s)"]
    WS["WS /ws/company/stream (16-tick ring)"]
    REST["POST /v1/company/actions + test stands"]
    PUB["catalog · macro · orderbook · RFPs · leaderboard"]
  end

  subgraph L1["L1 Data Spine — P2"]
    ING["Ingestor (epoch, seq, backfill)"]
    SHADOW["Shadow ingestor (laptop SQLite)"]
    POLL["Public pollers"]
    BB[("Postgres Ledger + Blackboard<br/>packets · projections · missions<br/>proposals · verdicts · directives · lessons")]
  end

  subgraph L2["L2 Deterministic Core — fast loop 1 s — P2"]
    MIS["Mission engine (durable state machines)"]
    DAEMON["1 s daemon: weather holds, refuel,<br/>launch windows, receipts, re-quotes"]
    GATE{{"SINGLE-WRITER GATE<br/>schema · caps · idempotency<br/>safety (P3) · budget (P4) · kill switch (P5) · human approval"}}
    DISP["Dispatcher (deterministic idempotency keys)"]
  end

  subgraph L3["L3 Truth Engines ($0, deterministic)"]
    PHY["Physics workbench (P3)<br/>azimuth · Kepler · Lambert · RK4 twin<br/>VM lint · sweeps → HITL · program registry"]
    ECO["Economics engine (P4)<br/>NEV model · unit economics · bid pricing · budgets"]
  end

  subgraph L45["L4 Harness + L5 Swarm — slow loop 15–120 s — P1"]
    ROUTER["Event router (deterministic triggers)"]
    STRAT["Strategist / CEO<br/>directives + budget envelopes"]
    FE["Flight Engineer<br/>step() code"]
    MP["Mission Planner<br/>transfers + vehicles"]
    TR["Trader / BD<br/>RFPs · markets · P2P · licensing"]
    FDIR["FDIR Analyst<br/>faults · step_site"]
  end

  WS --> ING --> BB
  WS --> SHADOW
  PUB --> POLL --> BB
  BB --> DAEMON
  BB --> ROUTER
  MIS <--> DAEMON
  ROUTER --> STRAT & FE & MP & TR & FDIR
  FE & MP & TR & FDIR & STRAT <-. tool calls .-> PHY & ECO
  STRAT -- directives --> BB
  FE & MP & TR & FDIR -- proposals --> BB
  BB -- approved proposals --> GATE
  DAEMON -- mission steps --> GATE
  PHY -. safety validators .-> GATE
  ECO -. budget validators .-> GATE
  GATE --> DISP --> REST
  REST -. receipts arrive on stream .-> WS
```

1. **Ingest loop (continuous, P2):** every packet → `stream_packets` (PK `(stream_epoch, seq)`) → projections (latest assembly vitals, flights, receipts, events, scans, fills, NEV series). Public pollers add market and RFP snapshots. Nothing else may poll the server for state.
2. **Fast loop (1 s, P2, no LLM):** for each active mission, evaluate its state machine against the latest projections. Examples: `AWAITING_WEATHER` → clear → submit the launch step through the gate. `LAUNCHED` + `flight_playback.success` → `IN_ORBIT`. Also reconcile intents ↔ receipts, run watchdogs (stream lag, cash floor, DSN guard), and re-quote resting orders per P4 policy.
3. **Slow loop (event-driven, P1):** the router turns blackboard events into agent tasks (deduped, rate-limited, budgeted). Agents read context through tools, call the truth engines, and write **proposals** (actions) or **directives** (policy). They never call the server.
4. **Verify loop:** the gate validates → the dispatcher sends with a deterministic key → `action_receipt` / `flight_playback` / `event` arrives on the stream → the ledger links receipt → intent → proposal → mission transition. **State advances only on stream evidence.**

## 5. Why a blackboard instead of an orchestrator that talks to agents

- **Durability:** agents are stateless. Restart any process and the work continues from rows.
- **Auditability:** for every action, judges can see *who proposed it, why, what the gate checked, what the server said, and what happened*.
- **Parallelism:** five humans and five agents work on separate tables and contracts without blocking each other.
- **Graceful degradation:** with no LLM budget left, approved missions still execute and deterministic playbooks still run.

## 6. Deployment topology (P5)

```
Azure (hack-rg, one region)
├── Container Apps environment
│   ├── gs-core   (1 replica, never scale to 0)  ingestor · pollers · mission engine · daemon · gate · dispatcher · /status
│   └── gs-brains (1 replica)                     event router · agent workers · team MCP server (HTTP, read-only)
├── PostgreSQL Flexible Server (Burstable)         ledger + blackboard; roles: gs_writer (core), gs_agent (brains: read + insert proposals/directives), gs_readonly (humans/MCP)
├── Container Registry (Basic)                     images built linux/amd64 (ACR Tasks are paused on free trial → build locally/Codespaces)
└── Log Analytics                                  container logs (judges: `az containerapp logs show --follow`)
Laptop (any teammate)
└── shadow ingestor (cookbook SQLite)              raw packet insurance; merge by (epoch, seq)
```

Split rationale: `gs-core` holds the WebSocket cursor and the only write path. Agent prompt changes (deployed often) must never restart it.

## 7. Failure modes and responses

| Failure | Detection | Response |
|---------|-----------|----------|
| WS disconnect / `stream_lagged` | ingestor | Reconnect with a fresh ticket + `after_seq`; HTTP backfill; dedupe by `(epoch, seq)` |
| Server epoch reset | `hello.stream_epoch` changed | Record the epoch, run one cold `GET /v1/company/state`, replay from 0, reconcile missions |
| `gs-core` restart | `/status` heartbeat | Resume from `stream_cursor`. Gap > 16 ticks → one cold resync. Shadow ingestor fills raw packets |
| Agent misbehaves (bad JSON, unsafe plan, spending spree) | gate verdicts, budget governor | Reject with reasons fed back to the agent; circuit breaker after N rejects; per-agent $/h cap |
| LLM credits exhausted / API down | harness | Router pauses LLM tasks; deterministic playbooks continue; Strategist directives keep their last values |
| Flight failure (RUD) | `flight_playback.outcome`, `event` | FailureAnalyst + Flight Engineer task; the failure becomes a regression seed; the program is demoted; that mission class is grounded until requalified |
| Off-Earth fault (thermal, `sel_latched`, cryo) | `event`, `telemetry_pulse` vitals | Onboard `step_site` FDIR reacts at zero lag (P3). FDIR Analyst proposes patches or `repair_assembly` |
| Weather scrub | `home_weather.clearance` | Mission holds in `AWAITING_WEATHER` (no override); P4 may approve a second pad elsewhere |
| 429 rate limit | client | Token bucket + `Retry-After`; developer scripts are throttled harder than production |

## 8. Mapping to what the organizers and judges look for

| Organizer subsystem / judge expectation | Where it lives |
|-----------------------------------------|----------------|
| 1 Stream ingestor & persistent DB | L1 (P2) |
| 2 Astrodynamics & local physics workbench | L3 physics (P3) |
| 3 Onboard software pipeline (GNC + FDIR) | `flight_sw/` + qualification pipeline (P3) |
| 4 Deterministic fast-loop control plane | L2 (P2) |
| 5 Strategic / multi-agent layer, team-owned MCP over DB | L4/L5 (P1) |
| "Two-speed boundary" | L2 vs L4/L5, visible on `/status` and in the dashboard |
| "Cloud logs, local test runs, onboard flight code, Durable traces" | Log Analytics, `qualification_runs`, `flight_sw/` + registry, mission/workflow history |
| Idempotency proof | `deduplicated: true` replay test, intents ledger |
