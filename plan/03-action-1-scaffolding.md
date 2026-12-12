# 03 — Action 1: Scaffolding (target: 10:10 → 10:50)

**Outcome:** a repo where five people can push code into their own directories in parallel, the ingestor is already capturing the stream, and there is a one-command path to Azure.
**Lead:** P1 (repo skeleton) and P5 (infra skeleton). P2 and P3 start their first real modules on top of it at 10:30.

Everything here can be done **before the match server URL arrives at 10:30**, because all specs are public. Only the catalog, home spaceport and token have to wait.

## 1. Checklist (in order)

### 1a. Repo skeleton — P1, 10:10–10:30
- [ ] Create the layout from [02 §1](02-interfaces-and-contracts.md#1-repository-layout--ownership-owner-p1-created-in-action-1). Put empty `__init__.py` files and **stub modules with the exact function signatures from 02 §7**, each raising `NotImplementedError`. Owners fill them in. Callers can code against them right away.
- [ ] `pyproject.toml` (uv). Dependencies: `httpx[http2]`, `websockets`, `psycopg[binary,pool]`, `pydantic>=2`, `pydantic-settings`, `anthropic`, `fastapi`, `uvicorn`, `typer`, `jsonschema`, `numpy`, `orjson`, `structlog`, `mcp` (FastMCP for the team MCP server). Dev dependencies: `pytest`, `pytest-asyncio`, `ruff`.
- [ ] `Makefile`: `dev` (uv sync), `test`, `lint` (ruff), `lint-vm`, `sweep`, `run-core`, `run-brains`, `run-shadow`, `migrate`, `image`, `deploy`.
- [ ] `src/groundseg/config.py` (pydantic-settings for every var in 02 §2) and `cli.py` (typer app `gs` with placeholder subcommands).
- [ ] `CLAUDE.md` (content in §2 below) so every teammate's Claude Code follows the same rules.
- [ ] `.env.example`. **Append to `.gitignore`:** `.mcp.json`, `spacerace-docs/.mcp.json`, `*.db`, `*.db-wal`, `*.db-shm`, `shadow/*.db`, `.env*` (already there).
- [ ] `tests/golden/`: cookbook expected values as failing tests that owners make pass:
  - `best_launch_azimuth(28.57, 35, 120 → leo_return 51.64°) == (45.0, 288.83, 3.95)`
  - `lint_vm(ascent_skeleton) == []`; `lint_vm("x is None") != []`
  - idempotency replay: second identical batch returns `deduplicated: true` (contract test with a mocked server)
  - ingestor: `INSERT … ON CONFLICT DO NOTHING` on `(stream_epoch, seq)`; epoch-reset path
- [ ] Push to `main`. Everyone pulls. **From here on, use short branches + quick PRs (or direct pushes into your own directories only).**

### 1b. Shadow ingestor — P2, starts at 10:31 (written before 10:30)
- [ ] `shadow/ingestor_sqlite.py` = the cookbook "16-Tick WebSocket Ingestor & SQLite Store" verbatim, plus `source='shadow'`. Run it on a laptop that stays open all day (`caffeinate -i make run-shadow` on macOS).
- [ ] Verify: `sqlite3 shadow/ground_segment.db "SELECT kind, COUNT(*), MAX(seq) FROM stream_packets GROUP BY kind;"` shows `telemetry_pulse` rows growing ~1/s.

### 1c. Infra skeleton — P5, 10:05–10:45 (does not need the server)
- [ ] Confirm Procedures 1–2 are done (5 Entra users, `hack-rg`, Azure Admin group). Check provider registration: `Microsoft.App`, `Microsoft.ContainerRegistry`, `Microsoft.DBforPostgreSQL`, `Microsoft.OperationalInsights` must be **Registered**.
- [ ] Create in `hack-rg` (its region): ACR (Basic), PostgreSQL Flexible Server (Burstable B1ms/B2s, PG 16, public access + firewall: Azure services + team IPs), database `groundseg`, roles `gs_writer`, `gs_agent`, `gs_readonly`, Container Apps environment.
- [ ] `docker/Dockerfile` (python:3.12-slim; `CMD gs core` default; `gs brains` via override), `.dockerignore`, `docker-compose.yml` (postgres:16 + core + brains).
- [ ] **ACR Tasks are paused on free-trial credit** (Procedure 3), so `az acr build` from the cookbook **will fail**. Build with `docker build --platform linux/amd64` in a **Codespace / the devcontainer** (native amd64, fast) or locally on a Mac (emulated, slow), then `docker push`.
- [ ] `infra/deploy.sh`: build → push → `az containerapp create|update` for `gs-core` and `gs-brains` (`--min-replicas 1 --max-replicas 1`, secrets via `--secrets` + `secretref:`).
- [ ] Hello-world deploy of `gs-core` with `/status` returning `{"healthy": true}` **by 10:50**.

### 1d. Match-server bootstrap — at 10:30 sharp (one person, scripted)
```bash
export SPACERACE_API_URL="https://<from Discord>"
curl -fsSL "$SPACERACE_API_URL/v1/health" | jq .          # note tick, tick_ms, default_match_ticks
curl -fsSL "$SPACERACE_API_URL/v1/event"  | jq .
# ONE call only. If it times out: do NOT retry; ask organizers / check whoami with any token you got.
curl -fsSL -X POST -H "Content-Type: application/json" \
  -d '{"name":"ButtonsMissing","email":"<lead email>","members":["P1","P2","P3","P4","P5"],"passcode":"<from Discord>"}' \
  "$SPACERACE_API_URL/v1/register" | tee ~/.spacerace_register.json | jq '{company_id, home_spaceport_id}'
# Share the token via password manager. Everyone:
export SPACERACE_API_TOKEN="sr-…"
curl -fsSL -H "Authorization: Bearer $SPACERACE_API_TOKEN" "$SPACERACE_API_URL/v1/company/whoami" | jq .
claude mcp add --transport http spacerace "$SPACERACE_API_URL/mcp" --header "Authorization: Bearer $SPACERACE_API_TOKEN"
curl -fsSL "$SPACERACE_API_URL/sdk/quickstart.sh" | sh     # → ./spacerace-docs/ (then: git rm --cached spacerace-docs/.mcp.json if added!)
```
- [ ] P2 starts the shadow ingestor immediately after `whoami` works.
- [ ] P3 caches `/v1/catalog` → `spacerace-docs/catalog.json` (committed) and DB table `catalog`.
- [ ] P4 snapshots `/v1/market/macro`, `/v1/rfps`, `/v1/p2p/listings`, `/v1/leaderboard`.

## 2. `CLAUDE.md` for the repo (paste as-is)

```markdown
# ButtonsMissing ground segment — rules for Claude Code
- Read plan/README.md and plan/02-interfaces-and-contracts.md before changing code.
- Python 3.12, package `groundseg`, uv. Run `make test lint` before pushing.
- Only edit files in the directories your human owns (see plan/02 §1). Ask before touching contracts.
- NEVER call POST /v1/company/actions or /v1/company/test-stand/* directly. Write a proposal JSON and use `gs propose`.
- NEVER poll /v1/company/state or /v1/company/telemetry in loops (metered: $2.5k–$25k). Read our Postgres instead.
- NEVER blindly retry /v1/register or test stands. Always send deterministic idempotency keys.
- Flight VM code (flight_sw/) must pass tools/lint_vm.py: no `is`, try, lambda, class, with, //=, %=, **=, only `import math`, ≤ 24,576 bytes.
- Use spacerace-docs/*.md as the spec. When unsure, check /v1/schema rather than guessing field names (deny_unknown_fields).
- Secrets (sr-… token, API keys, DB passwords, .mcp.json) never go in git, logs, or prompts.
- Claude model for runtime agents: claude-fable-5-2 (no temperature, no budget_tokens, no forced tool_choice, no prefill).
```

## 3. Claude Code kickoff prompt for Action 1 (P1 runs this now)

```text
Read plan/README.md, plan/02-interfaces-and-contracts.md and plan/03-action-1-scaffolding.md.
Create the repository skeleton exactly as in 02 §1: pyproject (uv, python 3.12, deps listed in 03 §1a),
Makefile targets, src/groundseg package with stub modules whose public functions match 02 §7 signatures
(raise NotImplementedError), config.py (pydantic-settings for every env var in 02 §2), a typer CLI `gs` with
the subcommands in 02 §10 as stubs, db/migrations/001_init.sql with the schema in 02 §3, tests/golden with the
cookbook golden tests listed in 03 §1a (expected to fail until owners implement), CLAUDE.md from 03 §2,
.env.example, and .gitignore additions. Do not implement business logic. Run `uv sync && make lint` and fix
any errors. Show me the tree when done.
```

## 4. Definition of done (10:50 check)

- [ ] `git clone && make dev && make test` works on every laptop (golden tests may fail; nothing may error on import).
- [ ] Shadow ingestor is writing packets. The `(epoch, seq)` count grows by about 1 per tick.
- [ ] `gs-core` hello-world is reachable at `https://<fqdn>/status`.
- [ ] Postgres is reachable from laptops (`psql "$DATABASE_URL_RO" -c 'select 1'`) and migration 001 is applied.
- [ ] Every teammate has the token, `claude mcp list` shows `spacerace … Connected`, and `./spacerace-docs/` exists.
