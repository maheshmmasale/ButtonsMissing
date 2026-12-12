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
