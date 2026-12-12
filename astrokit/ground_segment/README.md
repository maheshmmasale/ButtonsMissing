# ground_segment — Space Race ground-segment client

Python 3.11+, **standard library only** (urllib, socket/ssl, sqlite3). No
`websockets`/`httpx`/`requests`. Run everything from the repository root
(the directory containing `astrokit/`, `ground_segment/`, `tools/`).

| Module | What it does |
|---|---|
| `config.py` | `Config.from_env()`: base URL, token, paths, backoff, caps |
| `http_api.py` | `SpaceRaceAPI`: health/event/whoami, on-disk catalog cache, ws-ticket, stream backfill, `post_actions` (idempotency_key), flight test-stand helper with local preflight |
| `ws.py` | RFC 6455 client: handshake + accept check, client masking, 7/16/64-bit lengths, fragmentation (with interleaved control frames), auto Pong, Ping, close handshake, TLS/SNI |
| `store.py` | SQLite (WAL) schema from the stream-ingestor cookbook + extras and views |
| `ingestor.py` | Ticket → connect → hello/epoch/eviction → packets → backfill → backoff loop |
| `daemon.py` | Deterministic 1 s control loop, mission plugin hook, idempotency keys, receipt confirmation, example mission |

## Running

```sh
export SPACERACE_API_TOKEN=sr-...            # never commit this
export SPACERACE_API_URL=https://mntnview-hack.durableintel.com   # default
export SPACERACE_HOME_SPACEPORT=earth_kourou # from whoami.home_spaceport_id

python3 -m ground_segment.ingestor --db ground_segment.db -v     # process 1
python3 -m ground_segment.daemon --db ground_segment.db --dry-run # process 2
python3 -m ground_segment.http_api health|event|whoami|catalog   # one-shots
python3 tests/test_ground_segment.py                             # offline tests
```

`daemon --example` enables `ExampleOrbitMission` and **will POST real
launch_transit actions** (omit `--dry-run` only when you mean it, **and** set `SPACERACE_ALLOW_LEGACY_WRITER=1`: by default this library refuses live POSTs to `/v1/company/actions` because ground-segment's ActionGate is the single writer).

### Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `SPACERACE_API_TOKEN` | (none) | team token `sr-...` (required for company routes) |
| `SPACERACE_API_URL` | `https://mntnview-hack.durableintel.com` | base URL; WS URL derived (`https`→`wss`) |
| `SPACERACE_AUTH_SCHEME` | `bearer` | `bearer` → `Authorization: Bearer`, `x-api-key` → `X-API-Key` |
| `SPACERACE_SOURCE` | `custom` (daemon: `daemon`) | `X-Spacerace-Source` header |
| `SPACERACE_DB` | `ground_segment.db` | SQLite path |
| `SPACERACE_CATALOG_CACHE` | `.cache/spacerace_catalog.json` | `/v1/catalog` cache |
| `SPACERACE_HOME_SPACEPORT` | (none) | resolves `body_node_id="earth"` for the corridor check |
| `SPACERACE_COLD_RESYNC` | `off` | `off` / `compact` / `full` snapshot on epoch reset or eviction gap |
| `SPACERACE_BACKFILL_ON_GAP` | `1` | backfill when a live seq jumps past last_seq+1 |
| `SPACERACE_TICK_PERIOD` | `1.0` | daemon loop period (s) |
| `SPACERACE_HTTP_TIMEOUT` | `15` | HTTP/WS handshake timeout (s) |
| `SPACERACE_IDEM_KEY_MAX_LEN` | `64` | idempotency_key length cap |

## Documented (source)

* Auth `Authorization: Bearer sr-...` / `X-API-Key`; `X-Spacerace-Source`;
  `Accept-Encoding: gzip` (ICD /docs/protocol §1–2).
* Safe retries 0.35→0.8→1.6 s on 429/502/503/504/reset for GETs,
  `POST /v1/company/ws-ticket`, keyed `POST /v1/company/actions`; never for
  unkeyed actions or `POST /v1/company/test-stand/*` (ICD §2, SKILL.md).
* `POST /v1/company/ws-ticket` → `{ok, ticket: "wst-...", expires_in_seconds: 60}`;
  `WS /ws/company/stream?ticket=…&after_seq=N`; `hello` (no seq) with
  `stream_epoch, latest_seq, min_available_seq, buffer_evicted_before_seq`;
  `stream_lagged`; `GET /v1/company/stream?after_seq=N&limit=1..1000` looping on
  `has_more`; backoff 0.5→1→2→5 s; fresh ticket per connect (ICD §3.2, §4).
* Envelope `{seq, tick, kind, data}`; 9 kinds (ICD §5). Key storage by
  `(stream_epoch, seq)`; retention 16 ticks.
* Schema `stream_cursor`, `stream_packets`, `geoscan_cells`, `flight_logs`
  (stream-ingestor cookbook). Keys from `(mission_id, step_name, target_tick)`,
  confirm via `action_receipt` (hybrid-swarm cookbook).
* `{"actions": [...], "idempotency_key"}` → `{ok, company_id, queued,
  deduplicated}`; ≤64 actions/batch; ≤4 `launch_transit`/tick; Earth launches need
  `launch_azimuth_deg` in `[min_azimuth_deg, max_azimuth_deg]`, transfers need
  `tof_hours` (/docs/actions).
* Flight stand fields `blueprint_id, phase, body_node_id, spaceport_id,
  launch_azimuth_deg, payload_mass_t, script|program_id, booster_script, …`
  ($2,000/run) (/docs/flight-vm §4.1).

## Assumed (configurable / documented in code)

* **seq contiguity**: a live seq > last_seq+1 is treated as a gap and backfilled
  (`backfill_on_seq_gap`).
* **Cold resync** after epoch reset/eviction is *off* by default (the ICD
  recommends one snapshot, but `/v1/company/state` is metered). Gaps and epoch
  transitions are always logged in `stream_gaps` / `epoch_transitions`.
* **Same-epoch regression** (`hello.latest_seq < last_seq`, same epoch): old rows
  are archived under pseudo-epoch `-<transition id>` so the replay can't collide.
* **Receipt correlation**: `action_receipt` carries no idempotency_key; the default
  matcher looks for the action's `*_id`/`*_node` values in `summary`/`created_id`
  (an exact `idempotency_key` match is used if the server ever sends one). Missions
  can pass their own `receipt_match`. No receipt in 16 ticks → `unconfirmed`.
* **Idempotency key format** `mission.step.t<tick>`, sanitized to `[A-Za-z0-9._-]`,
  hashed suffix when > 64 chars (server max length is undocumented).
* **Corridor wrap**: if `max_azimuth_deg < min_azimuth_deg` the corridor wraps
  through north; otherwise the check is literal `min ≤ az ≤ max`.
* **Ascent on the stand without `launch_azimuth_deg`** is refused locally (server
  default undocumented). Lint uses `tools/lint_vm.py` (errors refuse; warnings pass).
* Catalog field names `earth_spaceports[].{id, lat_deg, min_azimuth_deg,
  max_azimuth_deg}`, `nodes[].orbital_elements` (/docs/physics); the node parent
  key is astrokit's assumption (see `astrokit/ephemeris.py`).
* Client keepalive pings every 20 s (server pings are always answered).
* Only one WS socket is used (cap is 32/team).

## Schema extras

`geoscan_cells` (+ `co2_atm_available`, source seq), `assay_discoveries`,
`epoch_transitions`, `stream_gaps`, `state_snapshots`, `action_dispatches`,
`mission_state`; views `telemetry` (one row per `telemetry_pulse`),
`assembly_telemetry` (one row per assembly per pulse), `action_receipts`.

## Writing a mission

```python
from ground_segment.daemon import Daemon, Intent
class Refuel:
    mission_id = "refuel-1"
    def step(self, ctx):                     # ctx.tick, ctx.telemetry, ctx.catalog, ctx.store
        a = ctx.assembly("asm_starter_lifter_1")
        if a and a.get("fuel_t", 1) < 1 and not ctx.step_active(self.mission_id, "refuel"):
            yield Intent(self.mission_id, "refuel", ctx.tick + 1,
                         [{"kind": "refuel_assembly", "assembly_id": a["assembly_id"],
                           "lox_tonnes": 100.0}])
Daemon(missions=[Refuel()]).run()
```

Keep `target_tick` stable for a given decision (persist plans with
`ctx.store.set_state`) — the key, and therefore deduplication, depends on it.
