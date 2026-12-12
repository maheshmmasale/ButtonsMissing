# Ayush’s 23 assigned issues · December 12, 2026

Reviewed main 6fe0e70, Azure recorder m37bbaba and observer m61f6a16. The 248-test baseline was run on 34ebb47. The intervening main change was documentation only. The release candidate including #120 and #122 passed 270 ground-segment tests with PostgreSQL, zero skips and four deprecation warnings. This report describes the pre-deployment audit.

## Five with acceptance evidence

| Issue | Evidence |
|---|---|
| #6 Orchestration | The [Azure check](two-speed-boundary.md) found 10 model calls and 10,904 cache reads. Budget alerts, authenticated stop, writer lease and gating have local tests. The live process remains in shadow. |
| #73 Specialist merge | fdd301b and e873073 are on main. The baseline exceeded 107 tests. |
| #75 Dashboard | [Live screenshot](screenshots/swarm-azure-61f6a16.png) and test_swarm_status.py cover decision display and redaction. |
| #82 Resource scheduling | test_resources_do_not_freeze_unrelated_repayment, test_repeat_fuel_after_done and test_human_order_conflict passed. |
| #83 Multi-step missions | test_multistep_gate passed for success and failed orbit. Receipt 4362 exposed a separate error-reporting problem. The new test_shipyard_rejection_blocks_without_retry passed locally. |

## Six that need proof or sign-off

| Issue | Remaining evidence |
|---|---|
| #74 Azure shadow | Running with team credentials and cached calls. Capture Log Analytics timing when there are candidates. Heartbeats alone do not prove the latency target. |
| #76 Event routing | Azure had launch, logistics, impact and subsystem_fault events. Replay yielded 32 fault signals and three milestones. The observed flight playback outcome was success. Obtain a recorded failure for crash coverage. |
| #78 Unattended controls | Stop, resume, automatic holds and time policy have tests. Run an authenticated stop on an isolated Azure revision. |
| #80 Trader | test_recorded_rfp_shadow offered a $180,000 bid against $178,500 exposure using a hypothetical qualified quote. A real Azure bid offer remains unverified. |
| #81 Human approvals | Expiry, funding and permission tests passed. The requested approved repayment receipt is missing. Do not create debt or transact for evidence. |
| #89 Team MCP | Five GET-only tools passed. Direct MCP server calls to list_missions and list_decisions returned 200 from Azure. Capture the requested Claude Code client transcript. |

## Ten with work remaining

| Issue | Remaining work |
|---|---|
| #8 Economy | Ledger reconciliation works in the corrected local build. No successful bid receipt was located. Record a funded, profitable bid only if qualified. |
| #32 Revenue asset | Blueprint bp-40671 registered. Build rejected at tick 3767. Re-evaluate a shipyard-compatible route or an Earth-buildable alternative with the team. No payload revenue verified. |
| #35 Durable | [Decision note](durable-decision.md) defers remote delivery. Confirm the receiver and prove workflow delivery or record a final decision to skip it. |
| #36 Sales | Three published listings (lst-38448, lst-38609, lst-39144). The directives show two software licenses and one survey service. No rideshare listing or settlement verified. |
| #72 Model responses | Structured output, 4096 output limit, thinking parsing and WAIT on refusal exist. This branch records truncations and refusal categories. Server-side fallback and its pricing remain disabled. |
| #77 Promotion | [Checklist](swarm-promotion.md) drafted. Reconcile open work and obtain operator sign-off. |
| #79 Budget | Branch releases definite rejected requests, retains uncertain charges, adds write-key-protected external spend updates and exposes totals on authenticated /swarm. Remaining work includes pricing fallback iterations, dashboard display and operator confirmation of a provider limit. |
| #85 Demo | [Evidence pack](two-speed-boundary.md) and README link on this branch. Link the published document from /status and verify it renders for the team. |
| #86 Replay | [Three synthetic baseline decisions](swarm-replay.csv) cost $0. This checks the pipeline only. Paid mode is disabled. Add a capped model comparison and historical market snapshots for bid evaluation. |
| #90 CI | Workflow passed actionlint and local tests in a clean Python 3.12 environment. Requires a hosted green Actions run. |

## Two proposed deferrals

| Issue | Reason |
|---|---|
| #87 Flight engineer | The current specialist can veto unsafe proposals. No validated model-generated patch and sweep. Keep flight software changes under human review. |
| #88 Fault analyst | The current specialist is deterministic. A recorded thermal event and audited model recommendation are missing. |

## Reproduction

Run from ground-segment with a local SQLite snapshot. Mock replay reads only the packet table and writes derived state to a temporary database. Supply a reviewed specialist config with home_site to include the mission planner. No team key is needed.

```sh
PYTHONPATH=.:../astrokit python -m scripts.swarm_replay --db snapshot.db --model mock > decisions.csv
python -m pytest -q tests/test_specialists.py -k audit
uv run ../scripts/tests/test_swarm_mcp.py
```

The CI workflow follows the [GitHub PostgreSQL service example](https://docs.github.com/en/actions/tutorials/use-containerized-services/create-postgresql-service-containers). Before enabling fallback, review [Anthropic's refusal and fallback documentation](https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback) and validate the cost of each model in a response.
