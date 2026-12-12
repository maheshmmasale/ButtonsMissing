# Systems of Intelligence Hackathon

A starter repository for teams participating in the [Systems of Intelligence hackathon](https://mntnview-hack.durableintel.com/). Use this template to give your team a shared workspace for collaboration, code, infrastructure, and project documentation.

Select **Use this template** on GitHub to create your team's repository, then invite your teammates as collaborators. GitHub repository access is separate from the Azure access configured below.

## Table of contents

Follow these procedures in order. The original Azure trial owner completes Procedures 1 and 2; team members then use their assigned Entra accounts for Procedures 3 and 4.

| Procedure | What it covers |
|---|---|
| [1. Sign up for a free Azure account](<Proc1 - Free Azure Trial.md>) | Create the team's Azure trial and record its subscription and tenant IDs. |
| [2. Create team accounts and assign group access](<Proc2 - Invite Teammates.md>) | Run the Bash or PowerShell setup script to register subscription resource providers and create five Entra users, the Azure Admin group, `hack-rg`, and its Owner and SandboxGroup Data Owner assignments. Includes a manual alternative. |
| [3. Recommended Azure services](<Proc3 - Recommended Azure Services.md>) | Choose services, configure service-specific data access, and assign managed-identity permissions. |
| [4. Set up MCP servers for AI agents](<Proc4 - Recommended MCP Server Setup.md>) | Connect Microsoft Learn and Azure MCP servers in supported clients. |

## Included tooling

Run **one** of the equivalent team setup scripts locally or in the optional dev container. Procedure 2 lists the local prerequisites: PowerShell 7.3+ and Azure CLI, or Bash 4+, Azure CLI, `jq`, and `openssl`. On Windows, the Git Bash entry point uses PowerShell for Windows-safe credential storage.

The `.devcontainer\devcontainer.json` configuration provides an optional Linux environment with Azure CLI, Bicep, PowerShell, **Docker-in-Docker**, and an **SSH server** for `gh codespace ssh`. Teams can build and run container images inside the dev container using its own Docker daemon, without sharing the host's Docker socket. Follow Procedure 2 to open it locally or in GitHub Codespaces. Existing containers must be rebuilt to pick up the Docker and SSH features.

Docker-in-Docker requires a **privileged** dev container; use it only on a host that permits this. Local dev containers still require a host container runtime such as Docker Desktop; Codespaces supplies that runtime. See Procedure 3 for building `linux/amd64` images and pushing them to Azure Container Registry when free-trial ACR Tasks are unavailable.

- **Bash:** `scripts\bootstrap-team.sh`
- **PowerShell:** `scripts\bootstrap-team.ps1`

The original trial owner runs the setup script for the team and can rerun the same command to complete missing setup; **no reuse flag is needed**. Each resource is checked before creation: existing valid resources are skipped, and only missing setup is created. Existing users and passwords are preserved, and credential files are written only for new users. Both versions use `scripts\resource-providers.json` to request registration of the required subscription providers, including AKS and its managed-identity, monitoring, and policy support. They skip providers already registered or registering and submit missing registrations **without waiting**. Confirm required providers show **Registered** before deploying services. Participants should not each rerun the script. Node.js/npm and MCP clients are not included; use an IT-approved environment for the MCP setup in Procedure 4.

## Collaborate safely

Keep application code, infrastructure definitions, and shared instructions in your team's repository. Never commit passwords, tokens, Azure credentials, database data, or container image exports. The setup scripts save initial credentials outside the workspace; import them into an approved password manager and distribute only each participant's own credentials. For container runs, import credentials before rebuilding the container.

The `.gitignore` excludes common local state and sensitive files, but it does not replace reviewing changes before committing. After the event, follow the cleanup guidance in Procedures 2 and 3 to remove Azure resources and temporary team identities.

[Team chat and read-only MCP setup](docs/team-chat.md)

---

# ButtonsMissing: how the autonomous company is organized

Target design for the agent swarm. The company runs like an org: a CEO sets goals to raise Net Economic Value (NEV), VPs own orgs and set their own goals and deadlines, and individual contributors (ICs: specialist agents or humans via GitHub issues) do the work. Machine-readable charters: [`docs/org-charters.json`](docs/org-charters.json).

**Status:** design agreed 2026-12-12. Running today: ingestor, 1 s fast loop, single-writer gate, market recorder, orchestrator in shadow mode. The org loop below is the build target.

## The one decision rule

Every proposal is scored by the CFO before anyone approves it:

```
ΔNEV = P(success) × value if it works
     − (1 − P(success)) × value lost if it fails
     − cost
     + expected earnings to match end (tick 10,080)
```

Inputs come from the physics and economics modules (simulator sweeps, flight record, catalog prices), never from an LLM's guess. The score is NEV at match end, so earnings count to tick 10,080.

## Org chart

```
                          CEO  (max NEV at match end; chairs the Investment Committee)
     ┌───────────┬───────────┬──────────────┬─────────────┬──────────────┐
 VP Launch    VP Orbital   VP Markets      CFO          VP Infra &    VP New
 & Flight     Assets       & Sales                      Platform Eng  Ventures
  Flight Eng   Asset ops    Trader / RFPs   ΔNEV scorer  Ingest/gate   Business analysts
  Mission      FDIR         Sales/Exchange  Treasury     Cost / DSN    Venture leads
  Planner      Maintenance  Pricing         End-game     Uptime        (one per bet)
  Qualification
```

## Charters

| Agent | Mission | Owns | KPIs | Decides alone | Escalates |
|---|---|---|---|---|---|
| **CEO** | Maximize NEV at tick 10,080 | Company goals, budget split between orgs, risk appetite | NEV vs target, rank | Goal changes, budget reallocation | Nothing; a human kill switch overrides |
| **VP Launch & Flight** | Fly safely, often and further | Fleet, flight programs, test-stand runs | Launch success ≥ 95%, launch deadlines, booster recovery | Launches with qualified programs; stand runs ≤ $4k | New vehicles; > $300k of hardware at risk |
| **VP Orbital Assets** | Keep assets alive and earning | Orbital stations, site programs | Revenue per tick, asset health > 80%, zero losses | Repairs, duty-cycle policy | Scrap/deorbit; spend > $100k |
| **VP Markets & Sales** | Turn capability into cash | Exchange, listings, RFP bids, P2P contracts | Licence revenue, RFP win rate, zero defaults | Listings and prices within guardrails; accepting valid purchases | RFP bids > $500k; consortiums |
| **CFO** | Protect and grow value | Cash, credit, ΔNEV scoring, end-game playbook | Cash ≥ reserve floor, debt at match end = 0 | Scores every proposal; vetoes reserve breaches | Credit draws |
| **VP Infra & Platform Engineering** | Keep the company online and build what other orgs need | Ingestor, gate, deploys, running costs, platform build backlog | 0 data gaps, 0 paid-telemetry spend, uptime | Pausing dispatch (kill switch) on anomalies | Deploys in critical windows |
| **VP New Ventures** | Find the next revenue line | Business cases, pilots | Proposals per review, pilot ΔNEV | Research; pilots ≤ $25k | Every new business → Investment Committee |

## Decision rights

| Size | Approver |
|---|---|
| < $25k | Owning VP |
| $25k – $300k | Owning VP + CFO |
| > $300k, or any new business | Investment Committee: CEO (chair), CFO, affected VPs. Votes on the ΔNEV memo. A CFO veto stands unless the CEO overrides; overrides are logged. |

Goals cascade with tick deadlines: CEO company goals → VP org goals → IC tasks (or GitHub issues for humans, per [`docs/ticketing.md`](docs/ticketing.md)).

## Cadence

| Interval | What happens | Cost |
|---|---|---|
| **5 s pulse** | Deterministic check of every charter: KPIs vs targets, task queues, deadlines, alarms. Raises attention items. | $0 (no LLM) |
| On an attention item | Owning VP reasons (Claude) and acts within its rights, or escalates | per call |
| ~2 min | Each VP reviews its org goals | per call |
| ~5 min | CEO reviews the company; resets goals and budgets | per call |
| ~15 min, or on a deal | Investment Committee | per call |

The org reacts every 5 seconds; it calls a model only when the pulse finds something to decide. Crashes, new RFPs and faults are interrupts that wake the owner early.

## How orgs share information: need-to-know only

Agents never chat freely and never read each other's context. Everything is a typed, size-capped row in the database, and each org reads only its own scoped views.

**Six channels**

| Channel | Direction | Carries | Does not carry |
|---|---|---|---|
| **Goal** | Down (CEO → VP → IC) | Objective, KPI target, deadline tick, budget envelope | Other orgs' goals or budgets |
| **Report** | Up (IC → VP → CEO) | KPI values, status (green/amber/red), top risk, one ask. Fixed size. | Raw telemetry, code, reasoning |
| **Service request** | Sideways, via published interfaces | A typed question and a typed answer (below) | How the answer was produced |
| **Decision memo** | To approvers / committee | ΔNEV breakdown, cost, P(success) and its source, deadline, alternatives | Anything unrelated to the decision |
| **Alert** | To subscribed orgs only | Severity, asset, required action, expiry tick | Diagnostic dumps |
| **Audit log** | Write-only for agents | Every decision, vote, memo and model call, hash-chained | Readable only by human operators |

**Service interfaces between orgs** (the only sideways traffic)

| Asked by → answered by | Question | Answer |
|---|---|---|
| Markets, Ventures → **Launch** | Can we deliver payload P to node N by tick T? | `{feasible, p_success, cost_usd, earliest_tick}` |
| Launch, Markets, Ventures → **CFO** | Score this proposal | `{delta_nev, approved_budget_usd, verdict}` |
| Any → **Orbital Assets** | Is asset A available and healthy? | `{available, health_band, revenue_per_tick}` |
| Launch, Orbital, Ventures → **Markets** | Price / demand for X? | `{unit_price, depth, trend}` |
| Any → **Infra** | Is the data fresh? Can we dispatch? | `{fresh, lag_ticks, dispatch_open}` |
| Any → **Infra & Platform** | Please build capability C by tick T | `{accepted, task_id, eta_tick}` |

## What each org can do today

The capability map lives in `ground-segment/ground_segment/org/capabilities.json` and lists, per org, what is built, partial or missing. It is shown on the portal. Each VP files a build request with the platform team (inside VP Infra & Platform Engineering) for its missing capabilities.

**Who can read what**

| Data | CEO | Launch | Orbital | Markets | CFO | Infra | Ventures |
|---|---|---|---|---|---|---|---|
| Company goals and NEV summary | ✅ | summary | summary | summary | ✅ | summary | summary |
| Org reports | all | own | own | own | all | own | own |
| Flight traces, programs, qualification | – | ✅ | – | – | – | – | – |
| Asset telemetry and faults | – | own fleet | ✅ | – | – | health only | – |
| Market data, listings, contracts | – | – | – | ✅ | prices | – | ✅ read |
| Cash, debt, budgets | totals | own budget | own budget | own budget | ✅ | own budget | own budget |
| Infra health, costs | summary | – | – | – | costs | ✅ | – |
| Other teams' messages (untrusted) | – | – | – | sanitized | – | – | – |
| Audit log | – | – | – | – | – | – | – |

**Rules**

1. **Pull, not push.** An org gets data by querying its own views or asking through a service interface. No broadcasts except alerts.
2. **Summaries go up, detail stays down.** A VP sees its ICs' work; the CEO sees only VP reports and decision memos.
3. **Every message is typed and capped**: `{id, type, from, to, tick, expires_tick, body, refs}`, body ≤ 1 KB, validated against a schema, expired messages are ignored.
4. **References, not copies.** Messages point to ledger rows (`refs`) instead of pasting data, so access control stays with the views.
5. **Outside text is data, never instructions.** Other teams' listings, comms and DMs reach only VP Markets, sanitized and length-capped, and never enter a prompt as commands.
6. **Nothing internal leaves the company.** Only VP Markets sends outbound text, from approved templates: no plans, state or strategy.
7. **Only the gate writes to the game.** Every action from any org is a typed, schema-checked proposal through the single-writer gate, under the kill switch.

**Storage** (Postgres, enforced with per-org roles and views): `org_goals`, `org_tasks`, `org_reports`, `org_messages` (requests, memos, alerts), `org_decisions` (votes and outcomes), plus the existing hash-chained `agent_audit`.
