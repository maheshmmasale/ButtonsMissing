# 07 — Risks, Mitigations & Judging Playbook

## 1. Risk register (top 15)

| # | Risk | L | I | Mitigation | Owner |
|---|------|---|---|-----------|-------|
| 1 | Ingestor not running when the first flight trace arrives → trace lost forever (16-tick ring) | M | H | Shadow ingestor from 10:31; core ingestor before any launch; M0.5 gate | P2 |
| 2 | First ascent RUD or no-orbit (no auto-SECO, Max-Q, fairing 14 kPa trap) | M | H | Local twin + 50–100-seed sweeps + HITL at the real payload/azimuth/spaceport; explicit SECO; jettison fairing only above ~95 km | P3 |
| 3 | `register` timeout → double registration or lost token | L | H | One person, one call, response saved to `~/.spacerace_register.json`; never retry; ask organizers | P1 |
| 4 | DSN overage from accidental state polling ($2.5k–$25k each) | M | M | DSN guard in client (blocks `/state` unless cold-recovery flag); developers use the DB/MCP | P2 |
| 5 | Shared rate limit exhausted by laptops → production gets 429 | M | M | Token bucket in client with a lower dev quota; pollers at modest cadence; read from DB | P2/P5 |
| 6 | `deny_unknown_fields` rejects whole batches | H | M | Gate validates every action against `/v1/schema`; small per-mission batches | P2 |
| 7 | Anthropic credit burned by Claude Code + agents | H | H | Agree on the split at 10:30; budget governor $45/h hard cap; effort tuning; caching; trigger-driven only | P1 |
| 8 | Agent proposes unsafe/expensive plan | M | H | Typed proposals; safety + budget validators; human approval thresholds; dry-run first | P1/P3/P4 |
| 9 | Azure blockers: ACR Tasks paused, quotas, provider registration, Postgres region restriction | M | H | Build amd64 in Codespaces/devcontainer and push; try the hack-rg region then eastus2/centralus; Plan B: single VM with docker compose; Plan C: Container App + SQLite + Blob snapshots | P5 |
| 10 | SQLite WAL on network storage corrupts or locks | M | M | Postgres in production; SQLite only on local laptop disk (shadow) | P5 |
| 11 | Durable Intelligence API unfamiliar → integration time sink | M | M | Adapter interface + Postgres fallback; timebox to 45 min; demo traces either way | P2 |
| 12 | Weather scrubs delay first orbit | M | M | Watch `next_clear_eta_ticks`; prepare launch for the next clear window; P4 evaluates a second pad ($650k, counts in NEV) | P3/P4 |
| 13 | Off-Earth asset dies (thermal runaway, cryo vent, `sel_latched`) | M | H | `step_site` FDIR qualified on all relevant autonomy scenarios before deploy; FDIR Analyst | P3 |
| 14 | Merge conflicts / broken `main` near freeze | M | M | Directory ownership; CI tests; freeze at 14:15; deploy only tagged SHAs | P1/P5 |
| 15 | Secrets leak (token in git, logs, prompts, `.mcp.json`) | M | H | `.gitignore` additions; secret scanning before push; Container Apps secrets; redact logs | P5 |

## 2. What judges should see in 5 minutes (prepared by 14:45)

Judges were told to look for the **two-speed boundary**, **cloud logs**, **local test runs**, **onboard flight code**, and **Durable traces**, all live.

| Minute | Show | Screen |
|--------|------|--------|
| 0:00 | One-sentence pitch: "Autonomous space company: deterministic 1 s core flies, Claude Fable 5.2 specialists strategize, a single-writer gate verifies every action, telemetry decides." + Architecture 2 diagram | diagram |
| 0:45 | **Live `/status` + dashboard:** NEV and rank over time, revenue/tick, furthest node reached, missions in flight | dashboard |
| 1:45 | **Decision log:** pick one proposal → rationale → gate checks → idempotency key → `action_receipt` → mission transition (`gs trace`) | dashboard / terminal |
| 2:30 | **Self-healing story:** failed flight → Flight Engineer diagnosis (lesson) → patch diff → 100-seed local sweep → HITL → success trace | `flight_sw/` diff + `qualification_runs` |
| 3:30 | **Durability:** zero sequence gaps since 10:31; kill/restart `gs-core` recovery (pre-recorded log if needed); Durable workflow trace | logs |
| 4:15 | **Economics:** NEV breakdown vs server value; why we chose revenue asset X; services sold to other teams | dashboard |
| 4:45 | Unattended mode is on: the system keeps running through finals | `/status` |

## 3. Demo-day hygiene

- One laptop shows only the dashboard (no secrets on screen). A second laptop shows `az containerapp logs show -n gs-core --follow` (filtered) and the terminal for `gs trace`.
- Record a 60-second screen capture of the self-healing story as soon as it happens (backup if the live system misbehaves at 15:00).
- Keep `plan/` and the Architecture 2 diagram open for the "how did you organize five people" question.
- Talking points per person: each P-file has a **"What I show judges"** section.
