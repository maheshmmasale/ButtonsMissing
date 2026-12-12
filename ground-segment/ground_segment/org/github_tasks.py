"""File one GitHub issue per open human task of the org loop, exactly once.

Tasks assigned to "human:<role>" are work the AI organisation needs a person to do. Each such task gets one
issue; the mapping task_id -> issue lives in org_github_issues, so a task is never filed twice. Failures are
not recorded and are retried on the next sync. Nothing here raises into the org loop.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from ground_segment.org.store import OrgStore

log = logging.getLogger(__name__)

DDL = ("CREATE TABLE IF NOT EXISTS org_github_issues (task_id TEXT PRIMARY KEY, issue_number INTEGER, "
       "url TEXT, created_at TEXT)")
HUMAN_PREFIX = "human:"
API_URL = "https://api.github.com/repos/{repo}/issues"
USER_AGENT = "buttonsmissing-org"
_CREDENTIAL = re.compile(r"\b(?:sr-[A-Za-z0-9_-]{8,}|sk-ant-[A-Za-z0-9_-]{8,})")


def _redact(text: str) -> str:
    return _CREDENTIAL.sub("[redacted]", text)


def issue_body(task: dict[str, Any]) -> dict[str, Any]:
    """Title, markdown body and labels for the GitHub issue that represents one org task."""
    assignee = str(task.get("assignee") or "")
    role = assignee[len(HUMAN_PREFIX):] if assignee.startswith(HUMAN_PREFIX) else assignee
    due = task.get("due_tick")
    detail = json.dumps(task.get("detail") or {}, indent=2, sort_keys=True, default=str)
    title = _redact(f"[org] {task.get('title') or ''}")[:120]
    text = "\n".join([
        f"**Org:** {task.get('org') or ''}",
        f"**Assignee role:** {role}",
        f"**Due tick:** {due if due is not None else 'none'}",
        "",
        "**Detail:**",
        "```json",
        detail,
        "```",
        "",
        "Filed automatically by the org loop.",
    ])
    return {"title": title, "body": _redact(text), "labels": ["ready", "human"]}


class GithubTasks:
    """`store` is needed for sync() and links(); without it sync() is a no-op and links() is empty."""

    def __init__(self, org: str, repo: str, token: str, http: Any = None, max_per_run: int = 3,
                 store: OrgStore | None = None) -> None:
        self.org = org
        self.repo = (repo or "").strip()
        self.token = (token or "").strip()
        self.http = http
        self.max_per_run = max_per_run
        self.store = store
        if store is not None:
            store.db._execute(DDL)

    def enabled(self) -> bool:
        return bool(self.repo and self.token)

    async def sync(self) -> list[dict[str, Any]]:
        """File issues for up to max_per_run pending human tasks. Returns the issues created in this call."""
        if not self.enabled() or self.store is None:
            return []
        created: list[dict[str, Any]] = []
        owned = self.http is None
        client = self.http
        try:
            if owned:
                client = httpx.AsyncClient(timeout=15)
            for task in self._pending()[: max(0, self.max_per_run)]:
                row = await self._file(client, task)
                if row is not None:
                    created.append(row)
        except Exception:
            log.warning("org github sync failed", exc_info=True)
        finally:
            if owned and client is not None:
                try:
                    await client.aclose()
                except Exception:
                    pass
        return created

    def links(self, org: str | None = None) -> dict[str, str]:
        """task_id -> issue url for every filed task of the given org (default: this instance's org)."""
        if self.store is None:
            return {}
        rows = self.store.db._fetchall(
            "SELECT g.task_id, g.url FROM org_github_issues g JOIN org_tasks t ON t.task_id = g.task_id "
            "WHERE t.org = ?", (org or self.org,))
        return {r["task_id"]: r["url"] for r in rows}

    def _pending(self) -> list[dict[str, Any]]:
        filed = {r["task_id"] for r in self.store.db._fetchall("SELECT task_id FROM org_github_issues")}
        tasks = self.store.tasks(org=self.org, status="open", limit=1000)
        pending = [t for t in tasks
                   if str(t.get("assignee") or "").startswith(HUMAN_PREFIX) and t["task_id"] not in filed]
        return sorted(pending, key=lambda t: t.get("created_tick") or 0)

    async def _file(self, client: Any, task: dict[str, Any]) -> dict[str, Any] | None:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
        }
        try:
            resp = await client.post(API_URL.format(repo=self.repo), json=issue_body(task), headers=headers)
            if resp.status_code != 201:
                return None
            data = resp.json()
            number = int(data["number"])
            url = str(data.get("html_url") or "")
            self.store.db._execute(
                "INSERT INTO org_github_issues (task_id, issue_number, url, created_at) VALUES (?,?,?,?)",
                (task["task_id"], number, url, datetime.now(timezone.utc).isoformat()))
            return {"task_id": task["task_id"], "issue_number": number, "url": url}
        except Exception:
            log.warning("org github issue for %s failed; will retry", task.get("task_id"), exc_info=True)
            return None
