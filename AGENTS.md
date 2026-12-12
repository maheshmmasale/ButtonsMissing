# ButtonsMissing — Agent Instructions

FrontierSwarms hackathon. Code flies, LLMs strategize, telemetry decides.

## Ticketing (GitHub Issues is the task system)
- Find work: `gh issue list --label ready`
- Claim before starting: `gh issue edit <n> --add-label claimed --remove-label ready`
- Heartbeat every 15 min: `gh issue comment <n> --body "status: ..."`
- Blocked: add label `blocked` + comment what you need
- New problem = new ticket: `gh issue create --title "[P1][area] ..." --label ready,<area>,P1 --body "Goal/Acceptance/Evidence"`
- Never close without evidence (telemetry / receipt id / test output) in a comment
- Never work on a ticket claimed by someone else

## Architecture rules
- Deterministic code flies; LLMs strategize and handle exceptions only
- Single-writer gate is the only component that writes to the sim
- Record every tick locally; server keeps only last 16. Ledger is source of truth
- No milestone counts without telemetry to prove it
- Orchestrator is event-driven (crash/RFP/milestone + 60s heartbeat), stateless calls with compact ledger summaries, prompt-cache static specs
- Anthropic credits are per team ($500): budget guardrails, cheaper models for routine work
- Secrets via env vars only, never in git. Model: claude-fable-5-2

## Codebase
- `astrokit/` physics/GNC math, flight twins, flight_sw scripts, ground_segment ingestor/daemon
- Qualify locally in twins before paying for HITL runs
- Small commits, push every 20-30 min

 Project Reference & Resources

Use the following primary references when working in this repository (Systems of Intelligence — Space Race Hackathon):

- **APIs, MCPs & Platform Docs:** https://mntnview-hack.durableintel.com/docs
  - Contains all hackathon APIs, MCP server specifications, wire protocols, and platform documentation.
- **Design Decisions Doc (Google Doc):** https://docs.google.com/document/d/16MfdkhKIu2Gqpx2w4zxzt2DfFvKy0uZz1dkuSejZEi4/edit?tab=t.tbldt3y8l8tw
  - Records team architecture and design decisions (`doc_id`: `16MfdkhKIu2Gqpx2w4zxzt2DfFvKy0uZz1dkuSejZEi4`, `tab`: `t.tbldt3y8l8tw`; use the `gdocs` skill to read or update it).
## Live play: read via ground-segment, not MCP (DSN metering)
- `/v1/company/state` and `/v1/company/telemetry` are metered (1 full pull per 32 ticks, 2 compact per 16, then $150-$25k each). Official spacerace MCP tools (hosted `/mcp`) hit the API directly and bypass our budget guard.
- In live play agents read state from ground-segment: the WS stream ledger and its $0 `GET /query/*` endpoints (`/query/telemetry`, `/query/packets`, `/query/receipts`, ...), and send actions only through the control loop / `POST /directives` / `POST /missions`.
- Official MCP is for **development only** (read ICD resources, `/v1/catalog`, `whoami`, smoke checks). Never call its state/telemetry tools from a running agent.
- Code that must pull metered endpoints goes through `astrokit.wire.DsnBudget` (shared ledger, per-window, fails closed). Env: `SPACERACE_FULL_PER_WINDOW`/`_FULL_WINDOW_TICKS` (1/32), `SPACERACE_COMPACT_PER_WINDOW`/`_COMPACT_WINDOW_TICKS` (2/16), `SPACERACE_DSN_BUDGET_DB` (SQLite file shared by astrokit and ground-segment).
