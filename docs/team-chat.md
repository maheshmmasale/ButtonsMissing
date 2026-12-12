# Team access

[Open mission chat](https://swarm-shadow.thankfulbeach-2d6ffa97.westus3.azurecontainerapps.io/chat) or [view public decisions](https://swarm-shadow.thankfulbeach-2d6ffa97.westus3.azurecontainerapps.io/status).

## Browser

1. Sign in with your assigned hackathon account in Azure Cloud Shell or Azure CLI. If needed, select the team subscription with the following commands.

   ```sh
   az login --tenant 615bf589-a34e-4050-b5de-b0a74fded1ba --use-device-code
   az account set --subscription 17b664e7-ff33-4bc1-82c5-7fcf58a02aba
   ```

2. Retrieve the shared team chat key privately. On macOS append ` | pbcopy` to copy directly. Keep the output out of chats, screenshots and source control.

   ```sh
   az containerapp secret show -g hack-rg -n swarm-shadow --secret-name team-chat --query value -o tsv
   ```

3. Paste it into **Team chat key** and select **Connect**. Ask “What did Claude last decide?” or “Which mission checks still need receipts?” The app sends the question, up to four earlier exchanges and a fresh recorder summary to the team Claude model. Each tab keeps its own thread in memory. New chat clears it. Reload or sign out also clears the key.

The shared key is scoped to read-only views and chat. Chat can spend up to $1 across the team within the existing $5 observer allocation, including pending reservations. Stop and unattended limits still apply. Chat replies are separate from strategic decisions. No chat or MCP tool sends commands or approves actions.

## MCP in Claude Code or VS Code

Install `uv` and sign in with Azure CLI as above. From the updated repo root run the following once for Claude Code.

```sh
claude mcp add --scope local buttons-swarm -- uv run --script "$PWD/scripts/swarm_mcp.py"
claude mcp get buttons-swarm
```

For VS Code open the repo root and start **buttons-swarm** from **MCP: List Servers** using the included workspace configuration. The stdio server reads the team key from Azure CLI on first use. A process-scoped `SWARM_TEAM_KEY` also works if you already have the team key. Never configure the model or operator credentials here. The MCP client uses its own assistant account for conversation. Use the web chat for team-funded inference.

Try “Use buttons-swarm to compare the latest Claude decision with the last five decisions. List active missions and cite tick numbers.” Tools include `list_decisions`, `list_missions`, `telemetry`, `action_receipts` and `market`. They send authenticated GET requests only to the team's observer. The latest receipts can span epochs. Do not treat earlier epochs as current confirmation. Empty markets can reflect stale data.

## Operator notes

Set a random 32+ character Azure secret named `team-chat` and reference it as `SWARM_TEAM_KEY` only on the observer. Rotate it when access changes, restart the observer and reconnect clients. No key is stored in the repo. Run `uv run --script scripts/tests/test_swarm_mcp.py` to exercise all five tool handlers offline.
