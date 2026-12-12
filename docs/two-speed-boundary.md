# How ButtonsMissing makes decisions

Open the [live observer](https://swarm-shadow.thankfulbeach-2d6ffa97.westus3.azurecontainerapps.io/status). Read the Source column first. A rules-based WAIT costs no model tokens. A Claude REVIEW asks a person to look at an outstanding qualification. It cannot send a game command.

```mermaid
flowchart LR
  Stream --> Recorder --> PostgreSQL
  PostgreSQL --> Specialists --> Eligibility --> Chooser[Claude or rules]
  Chooser --> Audit[Shadow decision log]
  Operator --> Approval --> MissionEngine
  PostgreSQL --> Control[1 second control loop]
  MissionEngine --> Control --> Gate[Writer lease and safety gate]
  Gate --> Simulator --> Stream
```

The deployed observer reads the recorder and keeps its own state in a different schema. The diagram shows the current separation. The strategy worker wakes for events and a 60-second heartbeat. Its [router and chooser](../ground-segment/ground_segment/orchestrator.py#L221) use a compact summary and a bounded set of options. The [central loop](../ground-segment/ground_segment/control_loop.py#L96) handles dispatch. [Mission verification](../ground-segment/ground_segment/missions.py#L451) looks for a receipt before advancing. The [writer](../ground-segment/ground_segment/writer.py#L65) holds the database lock. No live autonomous handoff has been demonstrated.

## What ran on Azure

On December 12, 2026, the read-only check of swarm-shadow revision m61f6a16 ran the repository's [audit verification](../ground-segment/ground_segment/audit.py#L120) against the existing swarm_shadow.agent_audit table. The first 82 rows verified with zero problems. They contained 72 decisions and 10 model calls. All 10 calls ended normally. Nine chose WAIT and one chose REVIEW. Cache reads totaled 10,904 tokens. At tick 2381 the model used 1,363 cached input tokens, 385 ordinary input tokens and 23 output tokens. At tick 2932 it chose REVIEW. No autonomous launch is claimed.

![Azure shadow dashboard at tick 3814 showing a rules decision at tick 3806](screenshots/swarm-azure-61f6a16.png)

For the manual mission, receipt 4349 at tick 3755 registered the blueprint. Receipt 4362 at tick 3767 rejected the build because it required an orbital shipyard. The deployed matcher timed out. A local regression test in test_payload_mission.py reproduces the rejection without resending.

## Reproduce the checks

Use a disposable ledger copy with the correct schema selected. The audit command initializes missing tables, so do not point it at an uninitialized live database.

```sh
cd ground-segment
PYTHONPATH=.:../astrokit python -m ground_segment.audit verify
python -m pytest -q tests/test_orchestrator.py -k 'operator_stop or stop_during_call'
```

The second command exercises the stop endpoint on a local test app. Do not demonstrate a stop on the team's live writer. For a workspace that collects Container Apps console logs, use this query. The figures above came from the database.

```kusto
ContainerAppConsoleLogs_CL
| where ContainerAppName_s in ("swarm-shadow", "ground-segment")
| extend msg = parse_json(Log_s)
| where (msg.component == "swarm" and msg.event in ("decision", "usage"))
    or (msg.component == "control_loop" and msg.event == "directive_submitted")
| project TimeGenerated, ContainerAppName_s, msg.event, msg.decision.choice, msg.result, msg.cache_read_input_tokens
| order by TimeGenerated desc
```

## Scope for judging

For #87, keep flight code changes human-reviewed. The existing specialist vetoes launches after a failure. No model generated a verified flight patch. For #88, keep deterministic fault handling. No thermal runaway classification by Claude was verified. Both generative roles are deferred for this demo because the observed failure is a fabrication constraint. The team still needs to decide their longer-term scope.
