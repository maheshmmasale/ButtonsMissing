# ButtonsMissing — Space Race Game Plan (Systems of Intelligence Hackathon, Sat Dec 12 2026)

> **Goal:** build an autonomous space company that **maximizes NEV (Net Economic Value, the leaderboard metric)** while **going as far as possible** (LEO → GEO → Moon → beyond) in the shared Space Race simulation, then **keeps running unattended** through judging (3:00 PM) and finals (4:30 PM).
>
> **Motto (from Architecture 1, kept):** *Code flies. LLMs strategize. Telemetry decides.* **Plus:** *One writer acts.*

## ⚡ Live status (updated 11:25)

| Fact | Value |
|------|-------|
| Company | `ButtonsMissing` · `co-36923` (already registered — **do not register again**) |
| Home pad | **Odyssey Sea-Launch Alpha** `earth_pacific_sea_alpha` · lat 0.05° · azimuth corridor **0–180°** · mfg ×1.25 · propellant ×1.22 |
| Clock | **1 tick = 2.5 s** (not 1 s) · match = 10,080 ticks ≈ 7 h · scoring = **NEV at match end** |
| Ingestor | **running** (laptop, `ground_segment.db`, epoch 6, 0 gaps) |
| Ascent | `flight_sw/ascent_v1.py`: **100/100 local seeds** at az **87.5° → `leo_equatorial`**, payload ≤ 13.5 t, shear ≤ 52 m/s. **Next: one $2k HITL, then first launch** |
| Best first payload | compute station kit, ≈11 t, ≈$2.4k/tick revenue, payback ≈160 ticks (see P4) |
| Storage decision | **SQLite WAL on local/VM disk** (the code is built this way). The Postgres design in 02 §3 is the scale-up path, not the plan for today |

### Run it
```bash
source tools/env_from_mcp.sh                     # loads token from gitignored spacerace-docs/.mcp.json (not printed)
PYTHONPATH=src python3 -m groundseg.ingestor      # persistent stream ingestor (all 9 packet kinds)
PYTHONPATH=src python3 -m groundseg.cli status    # cursor, gaps, latest telemetry, missions
python3 -m pytest -q                              # golden tests (azimuth, vis-viva, Lambert, lint, ascent, ingest, gate)
python3 tools/sweep.py flight_sw/ascent_v1.py --seeds 100 --az 87.5 --payload 11 --shear 40   # $0 local qualification
python3 tools/hitl_flight.py flight_sw/ascent_v1.py --az 87.5 --payload 11 --confirm         # $2,000 HITL
GATE_MODE=live PYTHONPATH=src python3 -m groundseg.missions first_orbit --az 87.5 --dest leo_equatorial --human-approved
PYTHONPATH=src python3 -m groundseg.cli cases     # business cases from catalog
```

## Read in this order (10 minutes)

| # | Doc | Who must read it |
|---|-----|------------------|
| 1 | This README (TL;DR, roles, rules) | Everyone |
| 2 | [06-timeline-and-milestones.md](06-timeline-and-milestones.md) | Everyone |
| 3 | Your personal plan in [`team/`](team/) | You |
| 4 | [01-architecture.md](01-architecture.md) (Architecture 2) | Everyone (skim), P1/P2 (deep) |
| 5 | [02-interfaces-and-contracts.md](02-interfaces-and-contracts.md) | Everyone before writing code |
| 6 | [00-event-requirements.md](00-event-requirements.md) (all rules + key numbers) | Reference |
| 7 | Action docs: [03 Scaffolding](03-action-1-scaffolding.md) → [04 Agent harness](04-action-2-agent-harness.md) → [05 Agent swarm](05-action-3-agent-swarm.md) | Owners |
| 8 | [07-risks-and-judging.md](07-risks-and-judging.md) | Everyone by 2:30 PM |

## The three actions

| Action | What | Done when | Lead |
|--------|------|-----------|------|
| **1. Scaffolding** | Python monorepo, shared contracts, DB schema, gate/mission skeletons, Docker, Azure deploy path | Every person can `make test` and push into their own directory without conflicts; ingestor running | P1 (repo) + P5 (infra) — **by 10:50** |
| **2. Agent harness** | Runtime that runs Claude Fable 5.2 agents safely: event router, tool registry, proposal-only write path, single-writer gate, budgets, decision log, replay/dry-run | One agent triggered by a real event produces a validated proposal that the gate executes or rejects with reasons | P1 (runtime) + P2 (gate/ledger) — **by 12:30** |
| **3. Agent swarm** | Specialist agents on the harness: Strategist, Flight Engineer, Mission Planner, Trader/BD, FDIR Analyst | Swarm runs unattended in Azure, NEV trending up, every action traceable proposal → verdict → receipt | P1 + domain owners — **by 2:15 (feature freeze)** |

## Team roles (five people)

| ID | Role | Owns (code dirs) | Personal plan |
|----|------|------------------|---------------|
| **P1** | Agent swarm architecture & implementation | `src/groundseg/agents/`, `src/groundseg/mcp_server/`, prompts | [team/P1-agent-swarm.md](team/P1-agent-swarm.md) |
| **P2** | Durability, data ingestion, telemetry | `ingest/`, `store/`, `ledger/`, `gate/`, `missions/`, `client/` | [team/P2-durability-ingestion-telemetry.md](team/P2-durability-ingestion-telemetry.md) |
| **P3** | Physics, rocket failures, validating agent-proposed rocket methods | `physics/`, `qualification/`, `flight_sw/`, gate *safety* validators | [team/P3-physics-rocket-reliability.md](team/P3-physics-rocket-reliability.md) |
| **P4** | Economics: high NEV while going far | `economics/`, gate *budget* validators, market playbooks | [team/P4-economics-nev.md](team/P4-economics-nev.md) |
| **P5** | Infra & Azure | `infra/`, `docker/`, `ops/` (supervisor, `/status`, dashboard), CI | [team/P5-infra-azure.md](team/P5-infra-azure.md) |

Write your name next to your ID in your team file when you start.

## Ten non-negotiable rules (from the server spec; breaking them costs money or the match)

1. **Start the stream ingestor before anything else happens.** The server keeps only **16 ticks** (16 seconds) of history; `flight_playback`, `action_receipt`, `recon_geoscan`, `event`, `dm_received` exist *only* on the stream. A laptop "shadow ingestor" runs from 10:31 until the Azure one is proven.
2. **Only the Gate writes to the server.** No person, script, or agent calls `POST /v1/company/actions` or the test stands directly. Use `gs propose <file.json>` for manual actions.
3. **Every action batch carries a deterministic `idempotency_key`** (`{mission_id}:{step}:{target_tick}`). HTTP 200 means *queued*, not *done*. Done = matching `action_receipt` on the stream.
4. **Never blindly retry** `POST /v1/register`, the metered test stands, or keyless action batches. Check `GET /v1/company/whoami` first.
5. **Never poll `/v1/company/state`.** Full snapshots: 1 free per 32 ticks, then **$2.5k–$25k each**. Read state from *our* database.
6. **No launch without a qualified program:** VM lint ✓ → local RK4 dispersion sweep 100% ✓ → HITL stand ✓ ($2,000). No auto-SECO exists on the server; no default retrograde.
7. **No `weather_override: true`** unless a human approves (1.65× wind shear + lightning RUD risk).
8. **Secrets never enter git:** `SPACERACE_API_TOKEN` (`sr-…`), `ANTHROPIC_API_KEY`, Durable token, DB password, and **`spacerace-docs/.mcp.json` / `.mcp.json` (contain the bearer token)**.
9. **One company token, one rate limit:** all laptops + Azure share one per-company token bucket. Production gets priority. Developers read from our DB/MCP, not the match server.
10. **Hosted `/mcp` is for development only.** The organizers' "anti-autopilot contract" forbids playing via chat/tool-call loops. Live ops = our deterministic daemon + gate.

## Key decisions already made (change only by team agreement)

- **Language:** Python 3.12 everywhere (cookbooks, flight VM subset, physics, Anthropic SDK). One package: `groundseg`.
- **Database:** SQLite WAL on local/VM disk today (built; see Live status). Postgres Flexible Server is the scale-up path.
- **LLM:** `claude-fable-5-2` (thinking always on; tune `output_config.effort` per agent; prompt caching; refusal fallbacks). See [04](04-action-2-agent-harness.md).
- **Architecture:** *Architecture 2 — Two-Speed Blackboard Swarm* evolves your Architecture 1 (Supervisor + Specialists). See [01](01-architecture.md).
- **Runtime split:** `gs-core` container (ingestor + fast loop + gate; never redeployed casually) and `gs-brains` container (agents; redeploy freely), both `--min-replicas 1 --max-replicas 1`.

## Open items to resolve at 10:30 huddle (5 min)

- [ ] Who registers the company (exactly **one** person, one call), and how the `sr-…` token is shared (password manager / Discord DM, **never** git or chat logs).
- [ ] Split of the **$500 Anthropic credit** between Claude Code dev usage (5 people) and the runtime swarm. Proposal: runtime swarm cap **$200**, dev **$250**, reserve **$50**. If teammates have personal Claude plans, use those for Claude Code.
- [ ] Confirm Azure Procedures 1–2 are complete (5 member accounts, `hack-rg`, Azure Admin group). If not, P5 runs them now.
- [ ] Durable Intelligence starter repo + token from check-in → P2.
- [ ] Link "the doc orz created" (noted in the Google Doc's first tab) here: `__________`.

## Where things live

```
plan/
├── README.md                         ← you are here
├── 00-event-requirements.md          ← every rule, number, endpoint, and limit we must respect
├── 01-architecture.md                ← Architecture 2 + critique of Architecture 1
├── 02-interfaces-and-contracts.md    ← DB schema, proposal schema, module APIs, env vars
├── 03-action-1-scaffolding.md
├── 04-action-2-agent-harness.md
├── 05-action-3-agent-swarm.md
├── 06-timeline-and-milestones.md
├── 07-risks-and-judging.md
├── diagrams/
│   ├── architecture-1-supervisor-orchestrator.png   ← from the Google Doc
│   ├── architecture-2-two-speed-blackboard.png      ← proposed (also added to the Google Doc)
│   └── make_architecture_2.py                       ← regenerates the PNG
└── team/  P1…P5 personal plans
```

Sources: every page of <https://mntnview-hack.durableintel.com/> (event, `/sim`, `/quickstart`, `/docs`, `/docs/skill`, `/docs/protocol`, `/docs/physics`, `/docs/flight-vm`, `/docs/actions`, `/cookbooks` + 6 cookbooks, `/resources`), the Architecture 1 diagram in the team Google Doc, and this repo's Procedures 1–4.
