# P5 — Infra & Azure

**Name:** ____________ · **Owns:** `docker/`, `infra/`, deployment, secrets, logs, `/status`, kill switch, uptime through 17:15.

## Decision (updated 11:25): SQLite on persistent disk, one writer process
The ground segment was built with `storage=sqlite` (WAL). SQLite WAL must **not** live on Azure Files/SMB. Pick one:
- **Plan A (recommended, simplest): one Ubuntu VM** (B2s) in `hack-rg` with a managed disk; `git clone`, `uv venv`, run ingestor + daemon under `systemd` (or `tmux`); SSH for judges' live logs. Back up `ground_segment.db` to Blob every 5 min (`sqlite3 .backup` → `az storage blob upload`).
- Plan B: Container Apps single replica (`--min-replicas 1 --max-replicas 1`) with the DB on **container-local disk** + 5-min Blob backup + restore on start. Image must be `linux/amd64`; ACR Tasks are paused on free trial → build in Codespaces/devcontainer and `docker push`.

## Steps
| By | Task | Done when |
|----|------|-----------|
| 11:45 | Create VM (`az vm create -g hack-rg -n gs-vm --image Ubuntu2204 --size Standard_B2s --generate-ssh-keys`); install python3.12/uv/git/sqlite3 | SSH works |
| 12:00 | Deploy repo; put `SPACERACE_API_TOKEN` in `/etc/groundseg.env` (chmod 600) — **never in git**; start `python -m groundseg.ingestor` as systemd service (Restart=always) | `gs status` on VM shows packets |
| 12:15 | Systemd unit for the mission daemon; `GATE_MODE` in env file; one-line kill switch: `sudo sed -i 's/GATE_MODE=.*/GATE_MODE=paused/' /etc/groundseg.env && sudo systemctl restart gs-daemon` | tested |
| 12:30 | Blob backup cron + `/status` (tiny FastAPI or `python -m http.server` serving `gs status` JSON every 10 s) | URL reachable |
| 13:00 | Laptop ingestor stays as shadow; compare `(epoch, seq)` with VM DB | 0 diff |
| 14:30 | Pin everything; record deployed git SHA; screens for judges (`journalctl -fu gs-ingestor`) | ready |

## Secrets
`spacerace-docs/.mcp.json` and `.mcp.json` contain the bearer token — **gitignored now**. `tools/env_from_mcp.sh` loads it without printing. Delete the RG after the event (Procedure 2/3 cleanup).

## What you show judges
Live logs on Azure, uptime since deploy, backup/restore, kill switch.
