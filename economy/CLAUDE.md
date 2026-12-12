# economy-ryan — Economy & Strategy track

Ryan's sub-directory of the team repo for the **Systems of Intelligence** hackathon
(Durable Intelligence × Anthropic × Microsoft, Sat 2026-12-12, Mountain View).
Site: https://mntnview-hack.durableintel.com/

## The challenge

"Autonomous Space Program": every team runs an agent swarm against one shared live
physics sim ("Space Race", hosted REST + WebSocket). Score is **NEV (net economic
value)** on `GET /v1/leaderboard`. Debt is subtracted from NEV.

## This track's job

Grow company NEV through the in-sim economy. Suggested timeline from the site:

| Time | Task |
|---|---|
| 10:30–11:30 | Pick a market angle, map the first supply chain |
| 11:30–2:00 | Publish utility tariffs, bid sealed RFPs, negotiate P2P contracts |
| 2:00–3:00 | Grow NEV, keep assets healthy into the 4:30 broadcast |
| 3:00 | Tools down. Floor judging: show the swarm running live, with logs |

Other tracks (teammates, elsewhere in the repo): Infra & Azure (ingestor, DB, control
loop), Physics & GNC (flight code), Durable + Claude (workflows, strategic agent).

## Layout

- `docs/economy-reference.md` — API cheat sheet for economy actions, endpoints, numbers
- `docs/strategy.md` — market angle, supply chain, open questions (living doc)
- `ECONOMY_BRIEF.md` — brief for the team: NEV formula, costs, revenue ranking
- `economy/` — Python module, stdlib only, read-only against the server. Run from this
  folder: `python3 -m economy.recorder | dashboard | nev_model | costs | starting_state`. The recorder reuses the team ingestor in `astrokit/ground_segment`; the dashboard reads only `data/`.
- `data/` — recorder output and starting snapshot (gitignored)
- `notes/` — scratch observations, price logs, decision log for the demo

Env vars: `SR_API_URL` (match server), `SR_API_TOKEN` (team token; never print or commit).
Never submit state-changing or money-spending actions without Ryan's say-so.

## Rules for working here

- Docs here were compiled from the hackathon site, not the live server. Check
  `GET /v1/catalog` and `/docs/actions` before trusting a number or field name.
- Always send an `idempotency_key` with `POST /v1/company/actions`. HTTP 200 only
  means enqueued; the result arrives later as an `action_receipt` stream packet.
- Unknown fields reject the whole action batch (400). Match the schema exactly.
- Never commit `SPACERACE_API_TOKEN`, `ANTHROPIC_API_KEY`, or Durable tokens.
- Telemetry pulls beyond the free DSN allowance cost money. Read from the team's
  database/stream ingestor, not repeated REST snapshots.
