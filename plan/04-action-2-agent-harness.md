# 04 — Action 2: Agent Harness (target: 10:50 → 12:30)

**Outcome:** a runtime where any agent can be defined in roughly 30 lines (role, tools, triggers, effort, budget), wakes on real events, reasons with Claude Fable 5.2 over **our** data and **our** truth engines, and can affect the world **only** by writing a typed proposal that the single-writer gate validates.

**Owners:** P1 (router, runtime, tools, budget, observability, MCP server). P2 (gate, dispatcher, ledger, WorldView). P3 and P4 supply validators and tool functions.

## 1. Components

```
              ledger rows (packets, missions, RFPs, faults, heartbeats)
                              │
                     ┌────────▼────────┐
                     │  EVENT ROUTER   │  deterministic: trigger table (02 §8), debounce, dedupe,
                     │                 │  concurrency ≤ 3 runs, per-agent cooldowns, priority queue
                     └────────┬────────┘
                              │ AgentTask(agent, trigger, subject, deadline_tick)
                     ┌────────▼────────┐
                     │  AGENT RUNTIME  │  build context → Claude loop (tools) → proposals/directives
                     │  (per task)     │  budget governor · refusal fallback · append-only transcript
                     └───┬─────────┬───┘
            tool calls   │         │ submit_proposal / issue_directive / write_lesson
       ┌─────────────────▼──┐   ┌──▼──────────────────────────┐
       │ TOOL REGISTRY      │   │ BLACKBOARD (Postgres)       │──► GATE (P2) ──► dispatcher ──► server
       │ read-only DB views │   │ proposals · directives ·    │       ▲ verdict fed back to the agent
       │ physics (P3)       │   │ lessons · agent_runs        │       │ (same task, next turn)
       │ economics (P4)     │   └─────────────────────────────┘
       │ flight_sw drafts   │
       └────────────────────┘
```

### 1.1 Agent spec (one file per agent in `agents/swarm/`)

```python
AgentSpec(
    name="flight_engineer",
    model="claude-fable-5-2",
    effort="high",                      # low | medium | high | xhigh | max  (output_config.effort)
    system_prompt="prompts/flight_engineer.md",
    tools=["get_state", "db_query", "get_flight", "get_program", "lint_vm", "simulate_flight",
           "save_program_draft", "read_lessons", "write_lesson", "submit_proposal"],
    triggers=["flight_failed", "program_needed"],
    max_turns=12, task_budget_usd=2.50, cooldown_ticks=30,
)
```

### 1.2 Runtime loop (manual loop, so we control budget, gate feedback and logging)

Rules specific to **Claude Fable 5.2** (verified against the Claude API reference):

- Model ID `claude-fable-5-2`. Price **$8 / MTok input, $40 / MTok output, cache reads $0.20 / MTok**. Thinking is always on and billed as output.
- **Do not send** `thinking`, `temperature`, `top_p`, `top_k` or `budget_tokens`. These return 400. Control depth with `output_config={"effort": ...}`. Start at `high`; use `medium`/`low` for routine agents.
- **No forced `tool_choice`** (`any`/`tool` returns 400). Use `auto`, name the tool in the prompt, and set `strict: true` on tool schemas (`additionalProperties: false`).
- **No assistant prefill.** Use the tool schema, or `output_config.format`, to get structured output.
- **Append-only history** inside a task. Never edit or drop earlier turns. Pass assistant `content` back unchanged, thinking blocks included. A new task means a new conversation; long-term memory lives in the DB (`lessons`, `directives`), not in transcripts.
- **Refusals:** check `stop_reason == "refusal"` before reading content. Enable server-side fallback (`betas=["server-side-fallback-2026-07-01"]`, `fallbacks="default"`).
- Long turns are possible. Use `max_tokens≈16000` non-streaming, or streaming with `.get_final_message()` for long code-writing turns. Set the SDK timeout to about 120 s and mark the task failed on timeout; the fast loop is unaffected.

```python
import anthropic
client = anthropic.Anthropic()          # ANTHROPIC_API_KEY from env / Container Apps secret

def run_task(spec, task, tools_schema, execute_tool, budget):
    messages = [{"role": "user", "content": render_task_context(task)}]   # volatile: state snapshot, trigger
    for turn in range(spec.max_turns):
        budget.check_or_raise(spec.name)
        resp = client.beta.messages.create(
            model=spec.model, max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
            output_config={"effort": spec.effort},
            system=[{"type": "text", "text": STABLE_SYSTEM[spec.name],          # role prompt + spec digest
                     "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
            tools=tools_schema,                                                # stable order, strict: true
            messages=messages,
        )
        budget.record(spec.name, resp.usage)                                   # tokens → $ → agent_runs
        if resp.stop_reason == "refusal":
            return log_refusal(task, resp)
        messages.append({"role": "assistant", "content": resp.content})        # append-only
        if resp.stop_reason == "end_turn":
            return finish(task, resp)
        if resp.stop_reason == "pause_turn":
            continue
        results = []
        for block in resp.content:
            if block.type == "tool_use":
                out, is_err = execute_tool(block.name, block.input, task)      # submit_proposal → gate verdict text
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": out, "is_error": is_err})
        messages.append({"role": "user", "content": results})                 # all results in ONE message
    return mark_exhausted(task)
```

### 1.3 Prompt caching layout (stable first, volatile last)

1. `tools` in a fixed, sorted order. Never vary the tool set within an agent.
2. `system`: the role prompt plus a **spec digest** for that agent (for example, the Flight Engineer gets the VM grammar, the telem keys and the ascent RUD/success criteria from `/docs/flight-vm` and `/docs/physics`). Cache it with `ttl: "1h"`, because triggers can be more than 5 minutes apart.
3. `messages[0]`: the task context. This includes the compact state JSON from `get_state()`, the trigger payload and the current directives.
4. Verify with `usage.cache_read_input_tokens > 0` on the second call. If it stays 0, look for a silent invalidator such as a timestamp in the system prompt or unsorted JSON.

### 1.4 Tools (all read-only except the three write tools, which only write *our* blackboard)

| Tool | Owner | Notes |
|------|-------|-------|
| `get_state()` | P2 | Compact JSON from `v_company_now` + `v_fleet` + active missions + open proposals + directives. Keep it under 4k tokens |
| `db_query(sql)` | P2 | `gs_agent` role (SELECT on views only), 2 s statement timeout, 200-row cap |
| `get_catalog(section, filter)` | P2 | From the cached `catalog` table |
| `get_flight(flight_id)` / `list_failures(n)` | P2 | Trace downsampled to ≤ 300 points + diagnostic + peaks |
| `best_launch_azimuth`, `porkchop`, `dv_budget`, `size_vehicle`, `node_state` | P3 | Truth engine |
| `lint_vm(source, entry)`, `simulate_flight(source, blueprint, seeds, env)` | P3 | $0 local twin. Returns a sweep summary, not raw traces |
| `get_program(name)`, `save_program_draft(name, phase, source)` | P3 | Writes `flight_programs(status='draft')` only |
| `nev_breakdown()`, `business_case(spec)`, `rfp_bid(rfp_id)`, `export_price(…)`, `spot_cost(…)` | P4 | Truth engine |
| `read_lessons(tags)` / `write_lesson(text, tags)` | P1 | Memory |
| `issue_directive(scope, content)` | P1 | **Strategist only** |
| `submit_proposal(proposal)` | P1→P2 | Strict schema = 02 §4. **Synchronous**: returns the gate verdict, so the agent can fix and resubmit in the same task |

No tool can call the match server's write endpoints. This is enforced by construction: the brains container holds no code path to `POST /v1/company/*`.

### 1.5 Budget governor (P1)

- Cost per call = `input × $8/M + cache_read × $0.20/M + cache_write × (premium rate) + output × $40/M`, computed from `resp.usage` and written to `agent_runs`.
- Hard caps: `LLM_BUDGET_USD_PER_HOUR` (default **$45**) and a per-task cap (`task_budget_usd`). When over the cap, the router only accepts `critical` triggers (flight failure, fault).
- Circuit breaker: 3 consecutive errors/refusals/gate rejections for an agent → cooldown 120 ticks + log a lesson.
- Expected spend (estimate, measure live): Strategist ~$0.15/call × 30/h ≈ $5/h; Trader ~$0.10 × 60/h ≈ $6/h; Flight Engineer ~$1–2/task × 5–10/h ≈ $10–15/h; FDIR/Planner ~$5/h → **≈ $25–35/h**. Over ~6.5 h (10:50–17:15) that is roughly **$160–$230**. This is why the README proposes a $200 runtime budget.
- Cheaper models are a **team decision, not a default**. If the budget gets tight, measure `claude-fable-5-2` at lower `effort` first. Only if that still costs too much, route Trader/triage work to `claude-sonnet-5-5` or `claude-haiku-5-5` (P1 + P4 decide).

### 1.6 Gate integration (P2)

- `submit_proposal` writes `proposals(status='pending')` and calls `gate.evaluate(proposal)` synchronously. The verdict goes back to the agent as the tool result.
- Gate pipeline: `schema` (`/v1/schema` JSON-Schema per action; unknown fields rejected) → `caps` (64/batch, 64/tick, 4 launches/tick, 500 t trades, 32 orders, …) → `idempotency` → `locks` (one mission per assembly) → `safety` (P3) → `budget` (P4) → `killswitch` (`GATE_MODE`) → `human` (thresholds).
- Approved proposals are dispatched by `gs-core` at `not_before_tick`. Intents link to receipts. The mission or agent sees the outcome in `v_decision_trace`.

### 1.7 Observability and evaluation (P1 + P5)

- `agent_runs` row per task: trigger, tokens, $, latency, stop reason, proposal ids, verdicts.
- `v_decision_trace` drives the dashboard's **Decision Log** panel. This is the core of the judge demo.
- **Dry-run first:** with `GATE_MODE=dry_run` the gate validates and logs everything but sends nothing. Every new agent runs in dry-run for at least one trigger before going live.
- **Replay eval:** `gs agent replay <agent> --trigger <flight_id|rfp_id> --db-snapshot <name>` re-runs an agent against frozen ledger rows, so prompt changes can be compared without touching the live match.
- **Team MCP server** (`mcp_server/`, FastMCP, read-only `gs_agent`/`gs_readonly` role): `query`, `get_state`, `get_flight`, `decision_trace`, `nev`. Claude Code users point at it to analyze the whole match history at $0 DSN cost (suggested by the organizers).

## 2. Milestones

| Time | Milestone | Evidence |
|------|-----------|----------|
| 11:15 | Runtime + budget governor + `submit_proposal` in dry-run; one "echo" agent proposes `set_peering_policy` from a heartbeat | `agent_runs` row, cache hit on the 2nd call, verdict `approved (dry_run)` |
| 11:45 | Event router live on real ledger events; Strategist v0 writes directives | Directive row after a heartbeat |
| 12:15 | Flight Engineer v0 reproduces a known failure in `simulate_flight` and proposes a patch → `local_pass` | `flight_programs` draft → `local_pass`; `qualification_runs` |
| 12:30 | **Harness DoD:** a real event → agent → validated proposal → gate (live) → receipt → mission transition, visible on `/status` | `gs trace <proposal_id>` shows the full chain |

## 3. Claude Code kickoff prompt for Action 2 (P1)

```text
Read plan/04-action-2-agent-harness.md and plan/02-interfaces-and-contracts.md (§3, §4, §8).
Implement src/groundseg/agents/harness/: AgentSpec dataclass; a manual Claude loop exactly following 04 §1.2
(model claude-fable-5-2, output_config effort, server-side fallback beta with fallbacks="default", system prompt
with cache_control ttl 1h, strict tool schemas, append-only messages, all tool_results in one user message,
refusal and pause_turn handling); a tool registry that maps tool names to Python callables with JSON-schema
validation of inputs; a budget governor that prices usage ($8/M in, $0.20/M cache read, $40/M out) and writes
agent_runs; and an event router that polls ledger tables every second, applies the trigger table in 02 §8 with
debounce and dedupe, and runs at most 3 tasks concurrently. submit_proposal must call gate.evaluate() and return
the verdict text to the model. Write unit tests with a fake Anthropic client. Do not call the match server.
```

## 4. Definition of done

- [ ] No agent can cause a server write except through `submit_proposal` → gate (grep: the brains package imports no dispatcher).
- [ ] Every LLM call is priced and logged. Hourly cap enforced. Cache hit rate > 60% after warm-up.
- [ ] Refusal, timeout, 429/5xx from the Claude API, and invalid tool input each have a test and degrade gracefully.
- [ ] Gate rejections are visible to the agent in the same task, and the agent can resubmit.
- [ ] Dry-run → live switch is one command (`gs gate live`), and the decision trace shows the mode for every proposal.
