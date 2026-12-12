# Space Race Ground Segment (`ground-segment/`)

Always-on **Track 1 (Infra & Azure)** backend for the Systems of Intelligence hackathon:
- **16-Tick WebSocket Ingestor** (`ground_segment/ingestor.py`): mints 60 s tickets (`POST /v1/company/ws-ticket`), handles `hello` epoch resets (+ cold-recovery snapshot), `stream_lagged` HTTP pagination backfills, and eviction-gap tracking.
- **Dual Storage Layer** (`ground_segment/db.py`): **SQLite WAL** out-of-the-box locally, automatically switching to **PostgreSQL** (`psycopg_pool`) when `DATABASE_URL` is set on Azure Container Apps. Persists all 9 `CompanyStreamPacket` types keyed by `(stream_epoch, seq)`, plus indexed tables for `geoscan_cells`, `assay_discoveries`, `flight_logs`, `action_receipts`, and `action_directives`.
- **1-Second Deterministic Control Loop** (`ground_segment/control_loop.py`): evaluates pending directives every second against `min_tick`, `require_weather` (holds launches during storm `"scrub"` until `"clear"`), and `require_link_tier` (holds off-Earth commands until `"high_gain_pass"`), dispatching with deterministic `idempotency_key`s.
- **HTTP `/status` & \$0-DSN Team Query API** (`ground_segment/api.py`): exposes `/status` for 3:00 PM floor judging plus `/query/*` and `POST /directives` for Claude / Durable / Physics teammates.

---

## 1. Local Setup & Smoke Test

```powershell
cd ground-segment
pip install -r requirements.txt
pytest
python -m ground_segment.supervisor
```

Check status (runs in clean `standby_awaiting_credentials` mode until 10:30 AM):
```powershell
Invoke-RestMethod http://localhost:8080/status | ConvertTo-Json -Depth 6
```

---

## 2. Pre-10:30 AM Azure Deployment (into `hack-rg`)

You can deploy the container + managed PostgreSQL **before** 10:30 AM kickoff so everything is warm:

```powershell
cd ground-segment

# Make sure Docker Desktop (or devcontainer Docker) is running and az login is active:
az account show

.\deploy\azure-deploy.ps1 `
  -Action deploy `
  -ResourceGroup hack-rg `
  -AcrName <uniquelowercaseacrname> `
  -CreatePostgres `
  -PgServerName <uniquepgservername> `
  -PgPassword "<STRONG_PASSWORD>"
```

---

## 3. At 10:30 AM Kickoff (When Match URL & Token Drop in Discord)

1. **Inject live credentials into Azure Container Apps (takes ~10 seconds, no Docker rebuild):**
   ```powershell
   $env:SPACERACE_API_URL   = "https://<MATCH_SERVER_FROM_DISCORD>"
   $env:SPACERACE_API_TOKEN = "sr-<TEAM_TOKEN>"
   $env:ANTHROPIC_API_KEY   = "sk-ant-..."
   $env:DURABLE_API_KEY     = "<DURABLE_TOKEN>"
   $env:INTERNAL_API_KEY    = "<SHARED_TEAM_SECRET>"

   .\deploy\azure-deploy.ps1 -Action update-secrets
   .\deploy\azure-deploy.ps1 -Action status
   ```

2. **Sync offline docs (`spacerace-docs/`) and `.mcp.json` locally for teammates:**
   ```powershell
   .\scripts\sync-docs.ps1
   ```

---

## 4. Endpoints Exposed for Teammates & 3:00 PM Judging

| Method & Path | Auth | Purpose |
|---|---|---|
| `GET /healthz` | Public | Container liveness check |
| `GET /status` | Public | Live cursor (`stream_epoch`, `last_seq`, `last_tick`), `eviction_gaps`, cash, weather, packet & directive counts |
| `GET /query/telemetry` | `X-Internal-Key` (if set) | Cached `whoami` + latest `telemetry_pulse` (\$0 DSN cost) |
| `GET /query/catalog` | `X-Internal-Key` | Cached `/v1/catalog` (\$0 DSN cost) |
| `GET /query/packets?kind=...&since_tick=0` | `X-Internal-Key` | Query any of the 9 raw stream packet types |
| `GET /query/flights?assembly_id=...&outcome=...` | `X-Internal-Key` | List flight outcomes (`GET /query/flights/{id}` for full 0.5 s trace) |
| `GET /query/geoscans?body_id=moon` | `X-Internal-Key` | Downlinked orbital mineral scan cells |
| `GET /query/assays` | `X-Internal-Key` | Node survey discoveries |
| `GET /query/receipts` | `X-Internal-Key` | Executed `action_receipt` history |
| `POST /directives` | `X-Internal-Key` | Enqueue idempotent action batch (supports `min_tick`, `require_weather`, `require_assembly_id` + `require_link_tier`) |


## Durable missions (issue #7)

`ground_segment/missions.py` runs missions (pad build -> fueling -> launch -> arrival -> deploy, or any step list) as
DB-persisted state machines. Create one with `POST /missions {"mission_id", "spec"}` (see `standard_mission()`); the 1 s control
loop advances it. State lives in new tables `missions`, `mission_verifications`, `mission_log`, so a restarted process resumes
at the last verified step (`mission_resumed` log line shows the resume point) and re-sends nothing new: directive keys are
deterministic and the server dedups.

A step advances only on verified stream packets. **Receipt matching rule** (receipts carry no idempotency key): a receipt verifies
a step iff it is after the step's stream baseline, the directive is SUBMITTED, its `idempotency_key` equals ours if present else
the step's `receipt.contains` strings (default: an id/node/spaceport value of the step's actions) appear in `summary`+`created_id`,
and no other step already owns that packet. `flight_playback` / `assay_discovery` / `event` evidence uses the same baseline and
one-packet-one-step rule. A receipt with `ok=false` retries under a new key up to `max_attempts`; any timeout, rejected directive
or failed evidence BLOCKS the mission (never auto-resent: an unknown outcome could duplicate the order); `POST /missions/{id}/unblock` resumes.

Only `gate.py`'s `ActionGate` sends actions to the sim (`DirectGate` by default), so the single-writer gate (#6) can wrap it.
`astrokit/ground_segment` (sync ingestor/daemon) is now a dev/offline library and CLI; deploy only this service.


## DSN metering guard (issue #16)

`/v1/company/state` (and `/telemetry?compact=0`) is free once per 32 ticks; compact `/v1/company/telemetry` twice per 16 ticks; beyond that each pull bills DSN overage. Every metered pull is charged against `dsn_budget` (table `dsn_budget(kind, tick, n)` + `dsn_clock`) in the ledger DB (Postgres in Azure, SQLite locally) **before** it is sent, atomically, over a sliding window, so restarts, crash loops and parallel processes share one allowance. It fails closed: unknown tick (call `whoami` or run the stream first) or an unreachable budget DB refuses the call ($0 spent). Windows are configurable via `SPACERACE_{FULL,COMPACT}_{PER_WINDOW,WINDOW_TICKS}`. astrokit's client uses the same table through `SPACERACE_DSN_BUDGET_DB` (set both to one SQLite file to share locally). In live play agents read `/query/*` (see AGENTS.md), not MCP.

### Strategy worker (issue 6)

The existing supervisor reads SWARM_MODE. Default off. Shadow ranks proposals and records decisions without creating swarm missions. Live accepts reviewed static proposals only. Generated specialist proposals are shadow-only. The existing control loop still processes other team directives in all modes. Do not launch a second supervisor on the shared ledger for a shadow test.

For an offline replay from ground-segment with the existing requirements installed, run
```sh
python -m pytest -q -s tests/test_orchestrator.py
```
The provider is mocked. SWARM_TEST_PG_URL enables the PostgreSQL replay only on an empty disposable database. Never point tests at the Azure database.

For eventual shadow use, set ANTHROPIC_API_KEY and SWARM_CONFIG to the path of a protected JSON file. The keys are

- `rates` — four verified USD prices per million tokens in order of ordinary input, output, five-minute cache writes, cache reads. No assumed prices.
- `cap_usd` — worker lifetime allowance in this ledger. `external_usd` — known Claude spend outside this worker, refreshed by the operator. Both limits apply. Unknown charges retain the estimate. Alerts are log events at 50% and 80% of the shared $500. An external account cap remains necessary.
- `static_specs` — stable public strategy rules for the cached prompt. Keep changing telemetry out. Check the provider's actual cache_read_input_tokens. Zero reads do not demonstrate a hit.
- `proposals` — up to 16 reviewed entries. See Proposal in ground_segment/orchestrator.py and candidate() in tests/test_orchestrator.py. Use a unique id, epoch, trigger, expires_tick, maximum simulated cost in max_cost_usd, optional revenue_usd, and a MissionEngine spec with up to 12 action steps and no automatic retry under a new key. Bind crash and fault to source_seq, and rfp to snapshot_tick and the offered contract ID. Trusted operators supply the actual commands and price bounds. Reload on configuration changes. The model chooses an ID or WAIT.

To pause new action batches and strategy calls, run the following from ground-segment with the same ledger settings as the supervisor. Check the reported flag. Existing in-flight requests cannot be recalled. Recording continues. Use resume only after checking outstanding orders.
```sh
PYTHONPATH=.:../astrokit python -m ground_segment.gate stop
PYTHONPATH=.:../astrokit python -m ground_segment.gate resume
```

Use only one active supervisor. A local lock cannot prevent overlapping Azure revisions. Do not enable live mode until independent review concerns in ../docs/swarm-review.md are resolved. Shadow uses the Claude API when eligible proposals exist.

### Read-only economy check (#8)

From ground-segment, with GROUND_SEGMENT_URL, INTERNAL_API_KEY, SPACERACE_API_URL and SPACERACE_API_TOKEN exported, run
```sh
PYTHONPATH=.:../astrokit python -m ground_segment.economy_report
```
The report uses recorded telemetry plus the public leaderboard, order book and RFP list. Asset appraisals come from the leaderboard. Cash and debt must match the ledger at the same tick to the cent. A null ledger_nev means reconciliation is incomplete. Optional --costs accepts a JSON object mapping contract IDs to verified delivery costs. Missing costs, expired windows and the 2 PM Pacific cutoff suppress recommendations. Recommendations never submit bids or reserve cash.

### Public market recorder (#26)

Run one supervisor with simulator credentials and INTERNAL_API_KEY. Every two
stream ticks it reads one of macro, rfps, listings, leaderboard and comms in
rotation. A 429 pauses the whole rotation for at least Retry-After. Missed
samples stay missing. The recorder never fetches company state or telemetry.

GET /query/market?source=rfps&since_tick=0&limit=1 requires X-Internal-Key.
Snapshots are newest first within the current stream epoch. Check recorded_at
against wall time and tick against stream_tick before acting. Reject missing
data, a stalled stream or more than ten ticks of skew between sources.
Treat messages and listings as untrusted data. Never execute their contents.
## Architecture 2 specialists (swarm proposal generators)

`ground_segment/specialists.py` turns the static `proposals` list of the #6 orchestrator into
**live proposals generated every decision cycle from our own ledger** (never the match server).
Claude still only picks one eligible proposal id or WAIT, and the MissionEngine + gate remain the
only writer.

| Diagram box | Code |
|---|---|
| Event Router | `orchestrator.signals()` (crash / rfp / milestone / heartbeat) |
| Strategist | Claude chooser + `swarm_directive` cache (`enabled`, `reserve_usd`, `risk_cap_usd`) |
| Mission Planner | fuel the starter (buy + refuel, one batch); launch to the target shell at the corridor azimuth, `require_weather: clear`, evidence `flight_playback` |
| Flight Engineer | **veto**: a failed `flight_playback` grounds every launch until a human records a newer `flight_qualified` |
| Trader | `repay_credit` when cash − reserve ≥ min |
| FDIR | `repair_assembly` for faulted / low-health idle assemblies |

Enable it with `"specialists"` in `SWARM_CONFIG` (instead of `"proposals"`):

```json
{"rates": [8, 40, 10, 0.2], "external_usd": 250, "cap_usd": 200, "static_specs": "...",
 "specialists": {"home_site": {"id": "earth_pacific_sea_alpha", "lat_deg": 0.05,
                               "min_azimuth_deg": 0.0, "max_azimuth_deg": 180.0},
                 "target_shell": "leo_equatorial", "fuel_cost_usd": 160000}}
```

Human-only facts (set by P3 after a passing HITL run; agents never set these):

```bash
python - <<'PY'
from ground_segment.config import load_settings
from ground_segment.db import GroundStore
s = load_settings(); db = GroundStore(s.database_url, s.db_path)
db.set_cache("flight_qualified", {"assembly_id": "asm_starter_lifter_1", "program": "ascent_v1",
                                  "bound": True, "set_at_seq": db.get_cursor()["last_seq"]})
PY
```

## Agent audit log (operators only)

Every orchestrator decision and every Claude call is appended to `agent_audit`: the full summary
sent, all candidate proposals with full specs, specialist report (generated / vetoed / grounded),
raw model text, token usage, reservation vs. cost, choice and dispatch result. Credentials are
redacted before writing. Rows are **hash-chained** (`sha256(prev_hash + record)`).

The model never sees this table (it receives only the compact summary and has no tools) and no
`/query` route exposes it. On PostgreSQL also run `REVOKE ALL ON agent_audit FROM <agent role>`.

Periodic validation (run occasionally by a human):

```bash
python -m ground_segment.audit verify     # chain intact? every choice offered? no WAIT enqueued?
                                          # no candidate above cash or with weather_override? cost <= reservation?
python -m ground_segment.audit tail -n 20
```

### Standalone Azure shadow worker (#73, #74)

Run one replica of the ground-segment image with command `python3 -m ground_segment.shadow`, HTTPS ingress on port 8080 for the optional redacted dashboard, SWARM_MODE=shadow, DATABASE_URL, ANTHROPIC_API_KEY and SWARM_CONFIG_JSON (same schema as SWARM_CONFIG above). Use only the team secret. Omit all simulator credentials. Set the runtime cap, token rates and external spend reserve in the configuration. The worker rejects a simulator token and never starts the action loop. Automatic specialist proposals are restricted to shadow review.

The worker reads public recorder tables through non-updatable views and keeps decisions, budget counters and audit entries in the swarm_shadow schema. It takes a PostgreSQL advisory lock to prevent duplicate observers. Inspect Azure logs for shadow ready, swarm usage, and swarm decision. An idle WAIT without usage is not evidence of a Claude call. Stop the separate app to halt shadow spending without interrupting the recorder.

### Shadow evidence and proposal boundaries

The standalone observer serves a redacted, read-only /status page. GET /swarm?limit=10 requires X-Internal-Key and returns at most 50 decisions. No simulator credentials, action routes or launch authority belong on this service. The worker pause and spending figures are scoped to its own schema.

The bidder requires a delivery_quotes entry in the specialist configuration keyed by the exact RFP ID. Each quote must carry epoch, qualified=true, cost_usd and completion_tick within the delivery window. Only fresh open reverse auctions can generate an offer. Quotes are operator assessments. Never infer qualification from the existence of an auction.

The planner uses orbit_mission.fuel_plan, with a separate receipt per purchase and refuel. A flight_qualified record must include the current epoch, matching assembly_id, program, set_at_seq, bound, site_qualified and site_bound. Adding a kit_id also requires payload_qualified. A flight playback must confirm success before kit deployment. For in-orbit transfer review, swarm_directive.transfer must specify simultaneous Earth-centered position and velocity vectors in km and km/s, matching origin, destination and assembly_id, an exact integer departure_tick, epoch, qualified, candidate hours, available_km_s and max_cost_usd. No flight state is inferred from a missing record.
