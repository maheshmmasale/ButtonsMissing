# What Is Infra? — Space Race Ground Segment Design

## 1. Role & Purpose (Track 1: Infra & Azure)
In the **Systems of Intelligence (Space Race)** hackathon, the simulation server only hosts the shared physics engine and wire protocol. Our team owns and runs the **Ground Segment**—the always-on cloud backend that ingests the real-time telemetry stream, stores full match history in **Azure Database for PostgreSQL**, executes deterministic 1-second actuation loops, and serves \$0-DSN data queries to our AI agents and teammates.

### Why Infrastructure Is Mechanically Required
- **16-Tick Ephemeral Stream Ring (`COMPANY_HISTORY_WINDOW_TICKS = 16`):** Critical packets (`action_receipt`, `flight_playback`, `recon_geoscan`, `assay_discovery`, `order_fill`, `event`, `dm_received`, and per-tick `telemetry_pulse`) evaporate from server memory after **16 ticks (~16 seconds)**.
- **Strict Cold-Recovery DSN Metering:** Full state snapshots (`GET /v1/company/state`) omit flight traces, mineral scans, receipts, and DMs, and cost steep in-sim DSN fees after **1 free pull per 32 ticks**.
- **1 Tick/Second Real-Time Tempo:** Weather fronts (`clear | caution | scrub`), rotating dish pass cones (`high_gain_pass | low_rate_beacon | occluded_blackout`), and orderbooks update every second—too fast for interactive LLM loops.
- **Must Stay Live Through Judging & Finals:** Laptop sleep or venue Wi-Fi drops cannot break our stream cursor between 10:30 AM kickoff, 3:00 PM floor judging, and the 4:30 PM livestreamed finals.

---

## 2. System Architecture

```
Space Race Match Server (REST + WS)
  │
  ├── POST /v1/company/ws-ticket  +  WS /ws/company/stream?ticket=...&after_seq=N
  │     │
  │     ▼
  │   [1. Stream Ingestor] ──(atomic upsert)──► [Azure PostgreSQL Flexible Server]
  │     • Handles hello epoch resets                 • stream_cursor (epoch, last_seq, gaps)
  │     • Handles stream_lagged HTTP backfill        • stream_packets (all 9 packet kinds)
  │     • Caches /v1/catalog & /v1/company/whoami    • geoscan_cells & assay_discoveries
  │                                                  • flight_logs (full 0.5 s RK4 traces)
  │                                                  • action_receipts & action_directives
  │                                                  • kv_cache (latest_telemetry, catalog)
  │                                                        │
  │   [2. 1s Deterministic Control Loop] ◄─────────────────┤
  │     • Reads latest_telemetry & PENDING directives      │
  │     • Holds launches on storm 'scrub' until 'clear'    │
  │     • Holds off-Earth cmds until 'high_gain_pass'      ▼
  │     • Dispatches POST /v1/company/actions        [3. HTTP Status & Team Query API (:8080)]
  │       with deterministic idempotency_key           • GET /status (public for 3 PM judging)
  │                                                    • GET /query/* ($0-DSN reads for agents)
  └────────────────────────────────────────────────────• POST /directives (enqueue actions)
```

All three ground services (`StreamIngestor`, `ControlLoop`, and the FastAPI server) run inside a single supervisor container on **Azure Container Apps** inside `hack-rg`, pinned to **`--min-replicas 1 --max-replicas 1`** so scale-to-zero never drops the WebSocket and two replicas never race on the stream cursor or double-submit orders.

---

## 3. Core Subsystems (`ground-segment/`)

### A. Azure Database for PostgreSQL Flexible Server (`ground_segment/db.py`)
- **Why PostgreSQL on Azure Container Apps:** Container local disks are ephemeral across revision redeploys, and SQLite WAL locking breaks over Azure Files (SMB). Managed PostgreSQL (`Standard_B1ms` burstable in `hack-rg`) survives every Container App redeploy and lets teammates, Claude Fable 5.2, and Durable workflows query live match data remotely over TLS. *(Local dev falls back automatically to SQLite WAL when `DATABASE_URL` is unset.)*
- **Idempotent Primary Key `(stream_epoch, seq)`:** Server restarts increment `stream_epoch` and reset `seq` to `1`. Keying `stream_packets` and `action_receipts` by `(stream_epoch, seq)` guarantees zero duplicates across reconnects and HTTP backfills.
- **Indexed Domain Tables:**
  - `geoscan_cells`: `(body_id, lat_deg, lon_deg, scanned_tick)` mineral grades, slope, boulder hazard, and solar mask.
  - `assay_discoveries`: per-node survey levels, deposits, and quirks.
  - `flight_logs`: indexed by `(assembly_id, tick DESC)` with outcome, achieved apoapsis/periapsis, booster recovery, and full 0.5 s telemetry JSON for crash diagnosis.
  - `action_directives` & `action_receipts`: tracks every action batch from `PENDING` → `SUBMITTED` (with `idempotency_key` and `deduplicated` verification) alongside execution receipts.

### B. 16-Tick WebSocket Ingestor (`ground_segment/ingestor.py`)
- Mints a fresh 60-second single-use ticket (`POST /v1/company/ws-ticket`) on every connect.
- Connects to `WS /ws/company/stream?ticket=...&after_seq=<last_seq>` with 20 s keepalive pings.
- **Reconnect State Machine:**
  - On `hello`: if `srv_epoch != stored_epoch` or `latest_seq < stored_seq`, resets epoch cursor, pulls one metered cold-recovery snapshot (`GET /v1/company/state`), and backfills from `after_seq=0`. Logs and counts any `buffer_evicted_before_seq` gap.
  - On `stream_lagged`: paginates `GET /v1/company/stream?after_seq=<last_seq>&limit=500` until caught up.
  - On disconnect: reconnects with capped exponential backoff (`0.5 s` → `5.0 s`).
- **Pre-Kickoff Standby Mode:** Runs healthy in `standby_awaiting_credentials` before 10:30 AM so cloud infra is warm and switches to live streaming as soon as `SPACERACE_API_URL` and `SPACERACE_API_TOKEN` are injected into Container App secrets.

### C. Two-Speed Control Plane (`ground_segment/control_loop.py`)
- **Fast Loop (1 s daemon):** Polls `PENDING` rows in `action_directives` against cached `latest_telemetry`:
  - `min_tick`: waits until calculated launch/transfer window tick.
  - `require_weather`: e.g., `"clear"`—automatically holds pad launches through advecting storm `"scrub"` fronts and fires on the exact tick weather clears.
  - `require_assembly_id` + `require_link_tier`: e.g., `"high_gain_pass"`—holds off-Earth actuation until AOS dish lock.
  - Safe HTTP retries (`0.35 s → 0.8 s → 1.6 s`, honoring `Retry-After`) on `429`/`5xx` using deterministic `idempotency_key`s; marks hard `4xx` rejections `FAILED` without blocking later directives.
- **Slow Strategic Loop (15–60 s / event-driven):** Durable Intelligence + Claude Fable 5.2 read `flight_logs`, `geoscan_cells`, and market events from PostgreSQL (or `/query/*`) at \$0 DSN cost, iterate flight VM scripts or economic plans, and push approved batches to `POST /directives`.

### D. Observability & Team Interface (`ground_segment/api.py`)
- **Public Judge & Health Endpoints:**
  - `GET /healthz`: liveness probe.
  - `GET /status`: live `stream_epoch`, `last_seq`, `last_tick`, `seconds_since_last_packet`, `eviction_gaps`, cash, home spaceport weather, packet counts by kind, and control-loop stats—ready to display alongside `az containerapp logs show --follow` during 3:00 PM floor judging.
- **Team Query & Actuation Endpoints (`X-Internal-Key` protected):**
  - `GET /query/telemetry`, `GET /query/catalog`, `GET /query/packets`, `GET /query/flights`, `GET /query/flights/{flight_id}`, `GET /query/geoscans`, `GET /query/assays`, `GET /query/receipts`
  - `GET /directives` & `POST /directives`

---

## 4. How Other Tracks Plug Into Infra
- **Track 2 (Physics & GNC):** Reads cached `/query/catalog` for spaceport azimuth corridors and J2000 elements; inspects `/query/flights/{id}` after flights; submits tested `upload_flight_software` + `bind_flight_software` + weather-gated `launch_transit` batches via `POST /directives`.
- **Track 3 (Durable + Claude):** Connects directly to Azure PostgreSQL (read-only or via `/query/*`) to trigger Claude Fable 5.2 on crash traces, geoscan flushes, and open RFPs, advancing Durable state machines only on verified `action_receipt` and `flight_playback` rows.
- **Track 4 (Economy & Strategy):** Queries `order_fill`, `event`, and `dm_received` packets from PostgreSQL and submits market trades, tariffs, and RFP bids through `POST /directives`.
