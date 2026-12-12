# #35 · Durable mission evidence, 12 December 2026

Postgres is authoritative. We can export committed transitions now. Keep
remote sends disabled until the organizers confirm the receiver and key.
Live Durable workflow integration and judging evidence remain pending.

The [event resources](https://mntnview-hack.durableintel.com/resources) say
the token, endpoint and starter repo come from check-in. The
[hybrid swarm cookbook](https://mntnview-hack.durableintel.com/cookbooks/hybrid-swarm-architecture)
calls for packet-backed transitions. Neither source specifies a workflow wire
protocol. The official game OpenAPI had no workflow routes. Local DURABLE_API_KEY
was empty and Azure's durable-key held a placeholder. The team's deployed
GET /missions returned 404. Portal integration still needs evidence.

## Read the trace

From ground-segment with DATABASE_URL or DB_PATH targeting an initialized
mission ledger, run the following command for one known mission.

```sh
PYTHONPATH=.:../astrokit python -m scripts.mission_trace "$MISSION_ID"
```

The command prints transition IDs, mission ID, step, attempt, phase, tick and
the stream epoch and sequence of evidence recorded by then. It excludes
action payloads, receipts' raw contents and free-text logs. SENT means a
step entered the send phase. Only packet-backed completion counts as evidence.
Inspect mission IDs for sensitive text before sharing. No simulator requests.

## Delivery contract

Our exporter uses [structured CloudEvents over HTTP](https://github.com/cloudevents/spec/blob/main/cloudevents/bindings/http-protocol-binding.md).
This is our proposed interface. Durable support for it is unconfirmed.
If the provider confirms a compatible receiver with Bearer authentication,
supply its exact HTTPS URL under durableintel.com as DURABLE_TRACE_URL and
a real DURABLE_API_KEY. Run the same command with --send. Otherwise adapt
only the transport to the provider's documented start, signal and get calls.

Delivery stops on the first failure. A 2xx stores a transport acknowledgement
in kv_cache for that receiver and event. A replay skips acknowledged events.
A timeout after a remote write can repeat a request with the same Idempotency-Key.
Confirm the receiver deduplicates it before replay. Run one exporter at a time.
The exporter has no path to the simulator and never updates mission state.

To prove the integration, compare a real mission's transitions and packet IDs
to the provider's workflow after restart. Save a redacted screenshot showing
the matching instance and receipt. An HTTP acknowledgement alone proves only
delivery. The automated tests replay a simulated mission against a mock server.
