# Post-Event Cleanup — ButtonsMissing (Dec 12, 2026)

Owner: Mahesh (Azure trial owner). Do in order. Check off with evidence.

## 1. Secrets exposed during event — rotate/revoke FIRST
- [ ] Anthropic team API key: revoke in platform.claude.com, create new only if needed.
      (Key was pasted in chat during event — treat as exposed.)
- [ ] Space Race team token (sr-...): ask organizers if rotatable; delete local copies
      (.mcp.json, /tmp/register.json, shell history, team chats).
- [ ] Mission Control team-chat secret: rotate in Azure Container App swarm-shadow.
- [ ] hack-user01-05 passwords: delete accounts (below) — passwords were shared with teammates.
- [ ] Search repo + issues + docs for leaked secrets:
      `git log -p | grep -Ei "sk-ant|sr-[a-f0-9]{8}|passcode"` and GitHub secret scanning alerts.

## 2. Azure (trial subscription 17b664e7-ff33-4bc1-82c5-7fcf58a02aba)
- [ ] Export anything worth keeping first: swarm-shadow logs, DB, /status snapshots, decisions.
- [ ] Delete resource group: `az group delete -n hack-rg --yes`
      (removes Container Apps incl. swarm-shadow, ACR, Cosmos/Postgres, storage, sandboxes)
- [ ] Verify nothing left: `az resource list --subscription <id> -o table`
- [ ] Delete Entra users hack-user01..05 and Azure Admin group (portal: Entra ID > Users/Groups).
- [ ] Check Cost Management: confirm $0 / within free trial; set budget alert or cancel trial
      if no further use (card was for identity verification; do not upgrade accidentally).
- [ ] Remove Azure MCP + Microsoft Learn MCP from Claude configs if not wanted:
      `claude mcp remove azure-mcp; claude mcp remove microsoft-learn`

## 3. Anthropic / Durable / Space Race accounts
- [ ] Anthropic Console: check credit balance + usage; revoke team key (above);
      remove teammates from workspace if added.
- [ ] Durable: export workflow/decision logs; revoke tokens.
- [ ] Space Race: export final whoami (NEV/cash/milestones), flight_playback, receipts for writeup.

## 4. GitHub
- [ ] Tag final submission commit: `git tag hackathon-final && git push --tags`
- [ ] Decide repo visibility: keep private, or scrub secrets/history before making public.
- [ ] Remove collaborators who no longer need access; delete Codespace
      (github.com/codespaces) — uncommitted work there is lost on delete, push first.
- [ ] Close/archive hackathon issues; keep final NEV/milestone evidence in one summary issue.
- [ ] Delete local clones' .mcp.json / spacerace-docs if they contain tokens (gitignored, still on disk).

## 5. Local machines (each teammate)
- [ ] Unset env vars: ANTHROPIC_API_KEY, SPACERACE_API_TOKEN (check ~/.zshrc, .env files).
- [ ] `claude mcp remove spacerace; claude mcp remove buttons-swarm`
- [ ] Delete /tmp/register.json, downloaded credential files.

## 6. Comms / accounts
- [ ] Discord: leave server or mute; delete any messages containing secrets.
- [ ] Google Doc (Architecture): check sharing settings; remove edit access if needed.
- [ ] Password manager: delete hack-user entries after accounts are gone.

## Evidence to close
- Azure resource list empty, Cost Management screenshot, revoked-key confirmation,
  final NEV/cash/milestones snapshot, git tag pushed.
