# P1 — Agent Swarm Architecture & Implementation

**Name:** ____________ · **Owns:** `src/groundseg/agents/` (harness + swarm + prompts), `src/groundseg/mcp_server/`, `src/groundseg/config.py`, `src/groundseg/cli.py`, repo skeleton, `CLAUDE.md` · **Also:** team integration lead and timekeeper (stand-ups, freeze at 14:15).

## Mission
Deliver Action 1's repo skeleton, then the **agent harness** (Action 2) and the **swarm** (Action 3). Agents must improve NEV decisions without ever being able to bypass the gate, burn the budget, or stall the fast loop.

## Your timeline

| Time | Do | Done when |
|------|----|-----------|
| 10:05–10:30 | Run the Action 1 kickoff prompt ([03 §3](../03-action-1-scaffolding.md#3-claude-code-kickoff-prompt-for-action-1-p1-runs-this-now)). Push the skeleton with stubs + golden tests + `CLAUDE.md` + `.gitignore` additions (`.mcp.json`!) | teammates can `make dev test` |
| 10:30 | Run the huddle: **one** registration, token sharing, $500 credit split (proposal: runtime $200 / dev $250 / reserve $50), Durable starter repo → P2 | open items in README checked |
| 10:35–10:50 | Everyone has MCP + `./spacerace-docs/`; fix skeleton breakages | M0 |
| 10:50–11:15 | Harness runtime: `AgentSpec`, manual Claude loop (04 §1.2), tool registry with JSON-schema input validation, budget governor (`agent_runs`) | fake-client unit tests pass |
| 11:15 | Echo agent in dry-run proposes `set_peering_policy` | `agent_runs` row, cache read > 0 on the 2nd call |
| 11:15–11:45 | Event router (polls ledger every 1 s; trigger table 02 §8; debounce/dedupe; ≤ 3 concurrent) | router unit tests; real heartbeat triggers |
| 11:45–12:15 | **Strategist v0** (directives only) → dry-run → live | directive rows; dashboard shows them |
| 12:15–12:30 | **Flight Engineer v0** with P3: replay a recorded failure/HITL trace → patch → `simulate_flight` → `local_pass` | registry draft → local_pass |
| 12:30 | **Harness DoD** with P2: event → agent → gate (live) → receipt → mission transition | `gs trace` full chain |
| 12:30–13:30 | **Trader v0** with P4 (RFP bids, software-licence listing); Strategist live | approved live proposals |
| 13:00–13:45 | **Mission Planner v0** with P3; team MCP server (FastMCP, read-only) for Claude Code users | planner proposals validated by safety |
| 13:30–14:15 | **FDIR Analyst v0**; replay eval; prompt/effort tuning from `agent_runs` costs | each agent has ≥ 1 approved live proposal |
| 14:15 | Call **feature freeze** | deployed SHA recorded |
| 14:45 | Lead the demo dry run | [07 §2](../07-risks-and-judging.md) script works |
| 14:55 | Flip `AUTONOMY_MODE=unattended` (with P5) | `/status` shows it |

## Design rules you enforce
1. Agents **only propose** (strict `submit_proposal` schema = 02 §4). The brains package must not import the dispatcher or any server-write client.
2. Agent context comes from **our DB and truth engines**, never from the match server (rate limit, DSN fees, anti-autopilot rule).
3. **Claude Fable 5.2 API rules:** `claude-fable-5-2`; no `thinking`/`temperature`/`budget_tokens`; `output_config.effort`; no forced `tool_choice`; strict tools; append-only history; refusal handling + `server-side-fallback-2026-07-01` with `fallbacks="default"`; stable cached system prompt (1 h TTL).
4. Every run is priced and logged. Hard cap `LLM_BUDGET_USD_PER_HOUR` (default $45). Critical-only triggers when over the cap.
5. Dry-run before live, for every agent and every prompt change that alters action types.

## Interfaces
- **You provide:** `AgentSpec`, `run_task`, the tool registry, `submit_proposal` / `issue_directive` / `write_lesson` tools, event router, budget governor, `agent_runs`, the MCP server, the `gs agent …` and `gs approve/reject` CLI.
- **You consume:** P2 `gate.evaluate(proposal) -> Verdict`, `WorldView`, ledger views (`v_company_now`, `v_fleet`, `v_decision_trace`, `v_failures`); P3 physics/qualification functions; P4 economics functions; P5 env/secrets and deploy.

## Claude Code prompts you will reuse
- Harness: the Action 2 kickoff prompt in [04 §3](../04-action-2-agent-harness.md#3-claude-code-kickoff-prompt-for-action-2-p1).
- Router: "Implement `agents/harness/router.py`: every second, read new rows since the last cursor from `stream_packets` (kinds `flight_playback`, `event`, `dm_received`), `missions` transitions, and `market_snapshots` (source `rfps`). Map them to AgentTasks per plan/02 §8 with debounce and dedupe keys. Use a priority queue (critical > milestone > heartbeat) and at most 3 concurrent tasks. Unit-test with fixture rows."
- New agent: "Create `agents/swarm/<name>.py` + `prompts/<name>.md` from plan/05 §2 and §4. Keep the prompt under 250 words; facts come from tools."

## Risks you watch
Credit burn (check `agent_runs` hourly); agents looping on gate rejections (circuit breaker); prompt-cache misses (look for volatile text in system prompts); router storms after reconnect backfills (dedupe on `(epoch, seq)`).

## What you show judges
The architecture diagram; the decision log of one proposal end to end; the agent roster with costs per hour; "agents cannot write to the sim; only the gate can"; the replay eval.
