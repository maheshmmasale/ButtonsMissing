# P2 — Durability, Data Ingestion & Telemetry

**Name:** ____________ · **Owns:** `src/groundseg/{client,store,ingestor,gate,missions}.py`, shadow ingestor, ledger views, Durable Intelligence adapter.

## Already built (11:20) — start from here
- `ingestor.py`: WS ticket → `/ws/company/stream?after_seq=N`; `hello` epoch reset + replay; eviction-gap logging (`gaps` table); `stream_lagged` → HTTP backfill; backoff 0.5→5 s; certifi TLS. **Running now** on Mahesh's laptop (`logs/ingestor.log`, `ground_segment.db`, epoch 6, 0 gaps).
- `store.py`: SQLite WAL, PK `(stream_epoch, seq)`, projections for **all 9 kinds** (`telemetry_ticks`, `assemblies_latest`, `receipts`, `commands_queued`, `flight_logs`, `geoscan_cells`, `assays`, `order_fills`, `events`, `dms`) + `intents`, `missions`, `mission_transitions`, `qualification_runs`.
- `client.py`: safe-retry policy, idempotent `post_actions`, **DSN guard** (`full_state()` raises unless `cold_recovery=True`), test stands never retried.
- `gate.py`: schema (deny unknown fields, from `spacerace-docs/schema.json`), caps, safety, budget, idempotency key `bm:{mission}:{step}:t{tick}`, `GATE_MODE` dry_run/live, intents ledger.
- `missions.py`: durable `first_orbit` state machine (fuel → refuel → upload → bind → weather hold → launch → verify on `flight_playback`).

## Your next steps
| By | Task | Done when |
|----|------|-----------|
| 11:40 | Run a **second ingestor** (another laptop or Azure) → separate DB file; compare `(epoch, seq)` sets | both grow; diff = ∅ |
| 12:00 | Pollers ($0, ~every 10 ticks): `/v1/market/macro`, `/v1/rfps`, `/v1/p2p/listings`, `/v1/leaderboard`, `/v1/comms` → `market_snapshots` table | rows growing, no 429s |
| 12:15 | Receipt ↔ intent reconciliation: match receipts by tick window and summary; mark `intents.status=confirmed/failed` | `gs status` shows confirmations |
| 12:30 | Generalize `missions.py` into a `MissionKind` registry (02 §6) + a single daemon running all active missions every second | `first_orbit` + `kit_deploy` run in one process |
| 13:00 | Durable Intelligence adapter (`start/signal/get`) mirroring `mission_transitions`; fallback = SQLite only (timebox 45 min) | traces visible in Durable UI |
| 13:30 | Chaos drill: kill ingestor for 10 s → restart → 0 gaps; kill for 60 s → gap logged + single cold resync | evidence in logs for judges |
| 14:00 | Views for agents: `v_company_now`, `v_fleet`, `v_decision_trace`, `v_failures` | P1 tools use them |

## Rules you own
Never poll `/v1/company/state`; one company rate-limit bucket (pollers modest); every write goes through `Gate.submit`; stream evidence is the only thing that advances missions.

## What you show judges
`gs status` (cursor, 0 gaps since start), the chaos drill log, intents → receipts trace, Durable traces.
