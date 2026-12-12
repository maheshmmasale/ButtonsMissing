# Ticketing: GitHub Issues + Projects

Shared task system for humans and the agent swarm. One source of truth.

## Board columns
Inbox -> Ready -> Claimed -> Running -> Blocked -> Verify -> Done

## Labels
- Area: physics, economy, ops, infra, orchestrator, demo
- Owner: agent, human
- Priority: P0, P1, P2
- State: ready, claimed, blocked, needs-telemetry

## Rules
1. Claim = lease: claim with timestamp, heartbeat comment every 5 min.
   Stale claim (>10 min, no heartbeat) returns to Ready.
2. One owner per ticket. Humans and agents are equal citizens.
3. No close without evidence: telemetry, receipt id, test output, or screenshot.
4. Orchestrator creates tickets from events (crash -> P0 physics ticket with trace).
   Specialists claim by label.
5. Humans reprioritize by dragging cards; agents poll every 30-60s.

## Agent commands
```bash
gh issue list --label ready --json number,title,labels
gh issue edit <n> --add-label claimed --remove-label ready
gh issue comment <n> --body "heartbeat: <status>"
gh issue comment <n> --body "evidence: <telemetry/receipt/test output>"
gh issue close <n>
```

## Setup checklist (one-time, human)
- [ ] Create Project board "ButtonsMissing Swarm" with columns above
- [ ] Create labels listed above (Settings -> Labels, or gh label create)
- [ ] Enable Issues -> "Set up templates" picks up .github/ISSUE_TEMPLATE/
