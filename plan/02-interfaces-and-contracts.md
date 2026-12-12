# 02 — Interfaces & Contracts (agree on these, then work in parallel)

These contracts let five people build at the same time without blocking each other. **Changing a contract requires telling the owner and everyone who depends on it in team chat.** The owner is listed per section.

## 1. Repository layout & ownership (owner: P1, created in Action 1)

```
ButtonsMissing/
├── CLAUDE.md                      # repo rules for Claude Code (rules from plan/README.md)
├── pyproject.toml                 # uv; package "groundseg"; python 3.12
├── Makefile                       # dev, test, lint, lint-vm, sweep, run-core, run-brains, deploy
├── .env.example                   # every env var below, no values
├── docker/Dockerfile              # P5 — linux/amd64, one image, two entrypoints
├── docker-compose.yml             # P5 — local postgres + core + brains
├── infra/                         # P5 — az scripts / bicep, deploy.sh, db roles
├── db/migrations/NNN_*.sql        # P2 — applied by `gs db migrate`
├── flight_sw/                     # P3 — VM programs: ascent_v1.py, booster_landing_v1.py, site_fdir_v1.py …
├── tools/lint_vm.py               # P3 — cookbook linter (CLI wrapper)
├── shadow/ingestor_sqlite.py      # P2 — standalone cookbook ingestor for laptops
├── spacerace-docs/                # downloaded ICDs (commit *.md/*.json; NEVER .mcp.json)
├── src/groundseg/
│   ├── config.py                  # P1 — pydantic-settings, reads env
│   ├── cli.py                     # P1 — `gs` entrypoint (subcommands registered by owners)
│   ├── client/                    # P2 — http (retry/idempotency/rate limit), ws ticket+stream
│   ├── ingest/                    # P2 — ingestor, backfill, projections, pollers
│   ├── store/                     # P2 — db pool, repositories, views
│   ├── ledger/                    # P2 — intents, receipt reconciliation, decision trace
│   ├── missions/                  # P2 — state machines, durable adapter, 1 s daemon
│   ├── gate/                      # P2 — gate core, dispatcher; validators/{schema,caps,safety(P3),budget(P4)}.py
│   ├── physics/                   # P3 — constants, astro, kepler, lambert, rk4, vehicle, dv
│   ├── qualification/             # P3 — vm_runner, sweeps, hitl, registry
│   ├── economics/                 # P4 — nev, markets, business_lines, rfp, credit, budgets, playbooks
│   ├── agents/                    # P1 — harness/ (runtime, router, tools, budget), swarm/ (agent specs + prompts)
│   ├── mcp_server/                # P1 — read-only team MCP over Postgres
│   └── ops/                       # P5 — supervisor, status API (/status, /dashboard), kill switch
└── tests/                         # mirrors src; golden tests from cookbooks
```

Rule: **you only edit files in your own directories** (plus `cli.py` subcommand registration). Cross-directory change = small PR + ping the owner.

## 2. Environment variables (owner: P5)

| Var | Example | Used by |
|-----|---------|---------|
| `SPACERACE_API_URL` | `https://<match-server>` | all |
| `SPACERACE_API_TOKEN` | `sr-…` (secret) | core, brains (read-only endpoints), devs |
| `DATABASE_URL` | `postgresql://gs_writer:…@<pg>.postgres.database.azure.com:5432/groundseg?sslmode=require` | core |
| `DATABASE_URL_AGENT` | role `gs_agent` | brains |
| `DATABASE_URL_RO` | role `gs_readonly` | humans, MCP server |
| `ANTHROPIC_API_KEY` | secret | brains |
| `ANTHROPIC_MODEL` | `claude-fable-5-2` | brains |
| `LLM_BUDGET_USD_PER_HOUR` | `45` | brains (budget governor) |
| `DURABLE_API_URL`, `DURABLE_API_KEY` | from check-in | core (mission engine) |
| `GATE_MODE` | `dry_run` \| `live` \| `live_manual` \| `paused` | core — boot default **`dry_run`** |
| `AUTONOMY_MODE` | `attended` \| `unattended` | core + brains — switch to `unattended` at 14:55 |
| `TEAM_IDEMPOTENCY_PREFIX` | `bm` | dispatcher |

## 3. Database (owner: P2; Postgres; `jsonb` for payloads)

```sql
-- L1: raw + cursor
CREATE TABLE stream_cursor (id int PRIMARY KEY CHECK (id=1), stream_epoch int NOT NULL, last_seq bigint NOT NULL, updated_at timestamptz DEFAULT now());
CREATE TABLE stream_packets (stream_epoch int, seq bigint, tick bigint NOT NULL, kind text NOT NULL, data jsonb NOT NULL,
  received_at timestamptz DEFAULT now(), source text DEFAULT 'core', PRIMARY KEY (stream_epoch, seq));
CREATE INDEX ON stream_packets (kind, tick DESC);

-- L1: projections (rebuilt from stream_packets; never the source of truth)
CREATE TABLE telemetry_ticks (tick bigint PRIMARY KEY, cash numeric, credit_debt numeric, beamed_rev numeric, compute_rev numeric,
  weather jsonb, in_transit int, queue_len int);
CREATE TABLE assemblies_latest (assembly_id text PRIMARY KEY, tick bigint, label text, node_id text, link_tier text,
  in_transit bool, health real, fuel_t real, battery_kwh real, bus_temp_k real, has_fault bool, data jsonb);
CREATE TABLE receipts (stream_epoch int, seq bigint, tick bigint, ok bool, summary text, created_id text, command_id text,
  execute_tick bigint, data jsonb, PRIMARY KEY (stream_epoch, seq));
CREATE TABLE flights (flight_id text PRIMARY KEY, tick bigint, assembly_id text, phase text, outcome text, diagnostic text,
  apoapsis_m real, periapsis_m real, peak_q_pa real, peak_g real, booster_recovered bool, data jsonb);
CREATE TABLE events (stream_epoch int, seq bigint, tick bigint, severity text, category text, message text, PRIMARY KEY (stream_epoch, seq));
CREATE TABLE geoscan_cells (body_id text, lat_deg real, lon_deg real, scanned_tick bigint, noise_sigma real, grades jsonb,
  terrain_slope_deg real, boulder_hazard real, horizon_sun_mask real, PRIMARY KEY (body_id, lat_deg, lon_deg, scanned_tick));
CREATE TABLE order_fills (fill_id text PRIMARY KEY, tick bigint, node_id text, commodity text, buyer_id text, seller_id text, price numeric, quantity numeric);
CREATE TABLE market_snapshots (id bigserial PRIMARY KEY, tick bigint, source text, data jsonb, fetched_at timestamptz DEFAULT now()); -- macro/orderbook/rfps/listings/comms/leaderboard
CREATE TABLE catalog (key text PRIMARY KEY, data jsonb, fetched_at timestamptz DEFAULT now());
CREATE TABLE nev_series (tick bigint PRIMARY KEY, nev_server numeric, nev_model numeric, rank int, breakdown jsonb);

-- L2/L4: blackboard
CREATE TABLE directives (directive_id text PRIMARY KEY, issued_by text, scope text, content jsonb, valid_from_tick bigint,
  superseded_by text, created_at timestamptz DEFAULT now());
CREATE TABLE proposals (proposal_id text PRIMARY KEY, agent text, mission_id text, kind text, rationale text,
  expected_nev_delta_usd numeric, cost_estimate_usd numeric, risk text, preconditions jsonb, actions jsonb,
  not_before_tick bigint, expires_tick bigint, verification jsonb,
  status text DEFAULT 'pending', -- pending|approved|rejected|needs_human|dispatched|confirmed|failed|expired
  verdict jsonb, created_at timestamptz DEFAULT now());
CREATE TABLE intents (intent_id bigserial PRIMARY KEY, proposal_id text, mission_id text, idempotency_key text UNIQUE NOT NULL,
  actions jsonb NOT NULL, http_status int, http_body jsonb, status text, -- sent|queued|deduped|http_error|confirmed|failed
  receipt_seqs jsonb, sent_at timestamptz, confirmed_at timestamptz);
CREATE TABLE missions (mission_id text PRIMARY KEY, kind text, state text, spec jsonb, owner text, locks jsonb,
  durable_workflow_id text, created_tick bigint, updated_tick bigint);
CREATE TABLE mission_transitions (id bigserial PRIMARY KEY, mission_id text, from_state text, to_state text,
  evidence jsonb, tick bigint, at timestamptz DEFAULT now());
CREATE TABLE resource_locks (resource text PRIMARY KEY, mission_id text, until_tick bigint); -- e.g. 'asm:asm_starter_lifter_1'

-- P3: flight software registry & qualification
CREATE TABLE flight_programs (sha256 text PRIMARY KEY, name text, phase text, version int, source text, author text,
  lint_ok bool, status text, -- draft|local_pass|qualified|uploaded|bound|retired
  qualified_for jsonb,       -- {blueprint_id, spaceport_id, target_node, payload_t_range, azimuth_deg}
  server_program_id text, created_at timestamptz DEFAULT now());
CREATE TABLE qualification_runs (run_id text PRIMARY KEY, sha256 text, kind text, -- lint|local_sweep|hitl_flight|hitl_autonomy
  params jsonb, result jsonb, pass bool, cost_usd numeric, created_at timestamptz DEFAULT now());

-- P1: agent observability & memory
CREATE TABLE agent_runs (run_id text PRIMARY KEY, agent text, trigger jsonb, model text, effort text,
  input_tokens int, cache_read_tokens int, cache_write_tokens int, output_tokens int, cost_usd numeric,
  latency_ms int, stop_reason text, proposals text[], error text, started_at timestamptz DEFAULT now());
CREATE TABLE lessons (lesson_id text PRIMARY KEY, source text, tags text[], text text, created_at timestamptz DEFAULT now());
```

Views P2 provides for everyone: `v_company_now` (cash, debt, NEV, rank, weather, counts), `v_fleet` (assemblies + mission + lock), `v_decision_trace` (proposal → verdict → intent → receipt → mission transition), `v_failures` (failed flights + events with diagnostics).

## 4. Proposal contract (owners: P1 + P2) — the only way anything reaches the server

```json
{
  "proposal_id": "prp-7f3a9c21",
  "agent": "flight_engineer | mission_planner | trader | fdir | strategist | human:<name> | playbook:<name>",
  "mission_id": "msn-0004",
  "kind": "launch | transfer | build | design | software | market | rfp_bid | contract | credit | ops | qualification",
  "rationale": "≤ 600 chars: why, and what evidence supports it",
  "expected_nev_delta_usd": 350000,
  "cost_estimate_usd": 212000,
  "risk": "low | medium | high",
  "preconditions": [
    {"check": "program_qualified", "sha256": "…", "phase": "ascent"},
    {"check": "weather_clear", "spaceport_id": "earth_cape_canaveral"},
    {"check": "cash_at_least", "usd": 500000},
    {"check": "lock_free", "resource": "asm:asm_starter_lifter_1"}
  ],
  "actions": [ { "kind": "launch_transit", "assembly_id": "asm_starter_lifter_1", "destination_node": "leo_return", "launch_azimuth_deg": 45.0 } ],
  "not_before_tick": 1840,
  "expires_tick": 1900,
  "verification": {"expect": "flight_playback", "match": {"assembly_id": "asm_starter_lifter_1", "outcome": "success"}, "within_ticks": 30}
}
```

- `actions[]` are **exact server action objects** (validated against `/v1/schema`; unknown fields are rejected by our gate *before* the server rejects the batch).
- Metered stand runs are proposals too: `kind: "qualification"` with a single pseudo-action `{"kind": "hitl_flight", …}` or `{"kind": "hitl_autonomy", …}`. The dispatcher maps these to the test-stand endpoints.

### Gate verdict

```json
{"status": "approved | rejected | needs_human", "checked_by": ["schema","caps","idempotency","safety","budget","killswitch"],
 "reasons": ["azimuth 31.0 outside corridor [35,120]"], "modified_actions": null, "idempotency_key": "bm:msn-0004:launch:t1840"}
```

### Validator interface (P2 hosts; P3 implements `safety`, P4 implements `budget`)

```python
class Validator(Protocol):
    name: str
    def check(self, proposal: Proposal, world: WorldView) -> list[str]: ...   # [] = pass; strings = rejection reasons
    def needs_human(self, proposal: Proposal, world: WorldView) -> str | None: ...  # reason, or None
```

`WorldView` (P2) is a read-only snapshot: `company` (cash, debt, credit ceiling), `fleet`, `missions`, `locks`, `weather`, `catalog`, `program_registry`, `budgets` (from directives), `tick`, `autonomy_mode`.

## 5. Idempotency keys (owner: P2)

`{prefix}:{mission_id or proposal_id}:{step}:t{target_tick}`, e.g. `bm:msn-0004:launch:t1840`, `bm:prp-7f3a9c21:0:t1902`. Same logical step ⇒ same key, always. Keys are stored in `intents.idempotency_key` (UNIQUE). A replay that returns `deduplicated: true` is success, not an error.

## 6. Mission state machine contract (owner: P2; mission kinds authored with P3/P4)

Base states (from the hybrid-swarm cookbook): `PLANNED → FUNDED → BUILT → FUELED → PROGRAMS_BOUND → AWAITING_WEATHER → LAUNCHED → IN_ORBIT|IN_TRANSIT → ARRIVED → DEPLOYED → OPERATING` plus `HOLD`, `FAILED`, `ABORTED`, `COMPLETE`.

```python
@dataclass
class MissionKind:
    name: str                                   # "first_orbit", "leo_to_geo_station", "booster_recovery", "lunar_lander" …
    steps: dict[str, Step]                      # state -> Step
@dataclass
class Step:
    enter_when: Callable[[Mission, WorldView], bool]       # guard (weather clear, window open, receipt ok …)
    make_actions: Callable[[Mission, WorldView], list[dict]]  # deterministic; becomes a proposal from playbook:<mission kind>
    verify: Callable[[Mission, WorldView], Literal["ok","fail","wait"]]  # reads receipts/flights/events from the ledger
    next_state: str; fail_state: str; timeout_ticks: int
```

Transitions happen **only** inside the 1 s daemon, and only on ledger evidence. Every transition writes `mission_transitions` (+ Durable workflow signal when that adapter is live).

## 7. Truth-engine APIs (owners: P3 physics, P4 economics) — pure functions, no I/O except catalog reads

```python
# physics (P3)
best_launch_azimuth(spaceport: dict, target_node: str) -> AzimuthPlan            # az, v_rot, dv_plane, inc_achieved
node_state(node_id: str, tick: int) -> StateVector                               # J2000 pos/vel in heliocentric + parent frames
lambert(r1, r2, tof_s, mu) -> (v1, v2)
porkchop(from_node, to_node, depart_ticks: range, tof_hours: list[float]) -> list[TransferOption]  # dv_eject, dv_capture, total, tof
dv_budget(blueprint_or_spec: dict, payload_t: float) -> DvBudget                 # per stage, ideal + estimated losses
size_vehicle(payload_t, target, constraints) -> StageSpec list                   # design_parametric_vehicle proposal body
simulate_flight(blueprint, program_src, phase, seeds, env) -> SweepReport        # local 0.5 s RK4 twin (+booster)
lint_vm(source: str, entry: str) -> list[str]
qualify(program_sha, context) -> QualificationReport                             # lint + sweep (+ optional HITL proposal)
check_launch(proposal, world) -> list[str]                                       # safety validator core
# economics (P4)
nev_breakdown(world) -> NevBreakdown                                             # mirrors server formula; compares to whoami
project_nev(plan: list[Proposal], world, horizon_tick) -> NevProjection
business_case(spec: dict, world) -> BusinessCase                                  # capex, opex, revenue/tick, payback ticks, ΔNEV, risk
export_price(commodity_or_export: str, q_world: float, tick: int) -> float
spot_cost(commodity, tonnes, spaceport) -> float                                  # ask × AMM × regional mult
rfp_bid(rfp: dict, cost_to_deliver: float, p_success: float) -> BidDecision
credit_policy(world) -> CreditDecision                                           # draw / repay / hold
budget_envelopes(world, directives) -> dict[str, float]                          # per business line
check_budget(proposal, world) -> list[str]; needs_human(proposal, world) -> str | None
```

## 8. Event router triggers (owner: P1, data from P2)

| Event (from ledger) | Debounce | Agent |
|---------------------|----------|-------|
| `flight_playback.outcome != success` | per flight | Flight Engineer (+ lesson write-up) |
| `event.severity in {warning, critical}` / vitals out of range | 5 ticks per assembly | FDIR Analyst |
| new RFP / RFP deadline within 30 ticks | per RFP | Trader |
| `dm_received`, consortium proposal in `/v1/comms` | per thread | Trader/BD |
| mission → `FAILED`, `ARRIVED`, `OPERATING`, first orbit | per mission | Strategist |
| directive asks for new mission class without a qualified program | per phase | Flight Engineer / Mission Planner |
| NEV drop > 5% in 60 ticks, cash < reserve | 60 ticks | Strategist (alarm) |
| heartbeat | 120 s Strategist, 60 s Trader | — |

## 9. `/status` contract (owner: P5, data from P2/P1)

```json
{"healthy": true, "tick": 1842, "stream_epoch": 1, "last_seq": 9120, "ingest_lag_ticks": 0,
 "gate_mode": "live", "autonomy_mode": "attended", "cash_usd": 3120000, "nev_usd": 4410000, "nev_rank": 7,
 "missions_active": 3, "proposals_last_10m": {"approved": 14, "rejected": 3, "needs_human": 1},
 "llm_spend_usd_last_hour": 21.4, "active_agent_runs": 1, "last_flight": {"id": "flt-0089", "outcome": "success"}}
```

## 10. CLI (`gs`) — everyone uses the same commands

`gs whoami` · `gs catalog sync` · `gs db migrate` · `gs ingest` · `gs shadow` · `gs core` · `gs brains` · `gs status` · `gs gate {paused|dry_run|live|live_manual}` · `gs propose <file.json>` · `gs approve <proposal_id>` · `gs reject <proposal_id>` · `gs trace <proposal_id|mission_id>` · `gs lint-vm <file> [step|step_site]` · `gs sweep <program> --seeds 100` · `gs hitl <program> --confirm` · `gs mission new <kind> …` · `gs nev`
