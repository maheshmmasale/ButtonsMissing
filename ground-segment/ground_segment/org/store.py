"""Org blackboard tables. Portable SQL (SQLite for tests, PostgreSQL in Azure) on top of a GroundStore.

Agents never talk directly: every goal, task, report, message, attention item and decision is a row here.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

DDL = [
    """CREATE TABLE IF NOT EXISTS org_goals (goal_id TEXT PRIMARY KEY, owner TEXT NOT NULL, set_by TEXT NOT NULL,
        objective TEXT NOT NULL, kpi TEXT NOT NULL, target REAL, deadline_tick INTEGER, budget_usd REAL,
        status TEXT NOT NULL DEFAULT 'active', created_tick INTEGER, updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS org_tasks (task_id TEXT PRIMARY KEY, org TEXT NOT NULL, assignee TEXT NOT NULL,
        goal_id TEXT, title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'open', due_tick INTEGER, created_tick INTEGER,
        detail_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS org_reports (report_id TEXT PRIMARY KEY, org TEXT NOT NULL, tick INTEGER NOT NULL,
        status TEXT NOT NULL, kpis_json TEXT NOT NULL, top_risk TEXT NOT NULL DEFAULT '', ask TEXT NOT NULL DEFAULT '',
        created_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS org_messages (msg_id TEXT PRIMARY KEY, type TEXT NOT NULL, sender TEXT NOT NULL,
        recipient TEXT NOT NULL, tick INTEGER NOT NULL, expires_tick INTEGER NOT NULL, body_json TEXT NOT NULL,
        refs_json TEXT NOT NULL DEFAULT '[]', created_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS org_decisions (decision_id TEXT PRIMARY KEY, proposer TEXT NOT NULL, title TEXT NOT NULL,
        kind TEXT NOT NULL, cost_usd REAL NOT NULL DEFAULT 0, delta_nev REAL, memo_json TEXT NOT NULL DEFAULT '{}',
        approvers_json TEXT NOT NULL DEFAULT '[]', votes_json TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL,
        actions_json TEXT NOT NULL DEFAULT '[]', tick INTEGER, created_at TEXT)""",
    """CREATE TABLE IF NOT EXISTS org_attention (item_id TEXT PRIMARY KEY, org TEXT NOT NULL, severity TEXT NOT NULL,
        kind TEXT NOT NULL, summary TEXT NOT NULL, tick INTEGER, status TEXT NOT NULL DEFAULT 'open', created_at TEXT)""",
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


class OrgStore:
    def __init__(self, db) -> None:
        self.db = db
        for stmt in DDL:
            db._execute(stmt)

    # ---- goals (down) ----
    def set_goal(self, owner: str, set_by: str, objective: str, kpi: str, target: float | None, tick: int,
                 deadline_tick: int | None = None, budget_usd: float | None = None) -> str:
        """One active goal per (owner, kpi); setting it again updates it."""
        gid = f"{owner}:{kpi}"
        self.db._execute(
            "INSERT INTO org_goals (goal_id, owner, set_by, objective, kpi, target, deadline_tick, budget_usd, status, "
            "created_tick, updated_at) VALUES (?,?,?,?,?,?,?,?,'active',?,?) ON CONFLICT (goal_id) DO UPDATE SET "
            "set_by=excluded.set_by, objective=excluded.objective, target=excluded.target, "
            "deadline_tick=excluded.deadline_tick, budget_usd=excluded.budget_usd, status='active', updated_at=excluded.updated_at",
            (gid, owner, set_by, objective, kpi, target, deadline_tick, budget_usd, tick, _now()))
        return gid

    def goals(self, owner: str | None = None, status: str = "active") -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM org_goals WHERE status=?", [status]
        if owner:
            sql += " AND owner=?"
            params.append(owner)
        return self.db._fetchall(sql + " ORDER BY owner, kpi", tuple(params))

    def close_goal(self, goal_id: str, status: str = "met") -> None:
        self.db._execute("UPDATE org_goals SET status=?, updated_at=? WHERE goal_id=?", (status, _now(), goal_id))

    # ---- tasks ----
    def add_task(self, org: str, assignee: str, title: str, tick: int, goal_id: str | None = None,
                 due_tick: int | None = None, detail: dict | None = None, task_id: str | None = None) -> str:
        """Pass a deterministic task_id to make creation idempotent (existing task is left untouched)."""
        tid = task_id or _id("tsk")
        self.db._execute(
            "INSERT INTO org_tasks (task_id, org, assignee, goal_id, title, status, due_tick, created_tick, detail_json, updated_at) "
            "VALUES (?,?,?,?,?,'open',?,?,?,?) ON CONFLICT (task_id) DO NOTHING",
            (tid, org, assignee, goal_id, title, due_tick, tick, json.dumps(detail or {}), _now()))
        return tid

    def update_task(self, task_id: str, status: str) -> None:
        self.db._execute("UPDATE org_tasks SET status=?, updated_at=? WHERE task_id=?", (status, _now(), task_id))

    def tasks(self, org: str | None = None, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM org_tasks WHERE 1=1", []
        if org:
            sql += " AND org=?"
            params.append(org)
        if status:
            sql += " AND status=?"
            params.append(status)
        rows = self.db._fetchall(sql + " ORDER BY created_tick DESC LIMIT ?", (*params, limit))
        for r in rows:
            r["detail"] = json.loads(r.pop("detail_json"))
        return rows

    # ---- reports (up) ----
    def add_report(self, org: str, tick: int, status: str, kpis: dict, top_risk: str = "", ask: str = "") -> str:
        rid = _id("rpt")
        self.db._execute("INSERT INTO org_reports (report_id, org, tick, status, kpis_json, top_risk, ask, created_at) "
                         "VALUES (?,?,?,?,?,?,?,?)", (rid, org, tick, status, json.dumps(kpis), top_risk[:200], ask[:200], _now()))
        return rid

    def latest_reports(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for r in self.db._fetchall("SELECT * FROM org_reports ORDER BY tick DESC, created_at DESC LIMIT 200"):
            if r["org"] not in out:
                r["kpis"] = json.loads(r.pop("kpis_json"))
                out[r["org"]] = r
        return out

    # ---- messages (raw insert; validation lives in org/messages.py) ----
    def post_message(self, type_: str, sender: str, recipient: str, tick: int, expires_tick: int,
                     body: dict, refs: list | tuple = ()) -> str:
        mid = _id("msg")
        self.db._execute("INSERT INTO org_messages (msg_id, type, sender, recipient, tick, expires_tick, body_json, refs_json, created_at) "
                         "VALUES (?,?,?,?,?,?,?,?,?)",
                         (mid, type_, sender, recipient, tick, expires_tick, json.dumps(body), json.dumps(list(refs)), _now()))
        return mid

    def messages(self, recipient: str | None = None, sender: str | None = None, types: tuple = (),
                 since_tick: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM org_messages WHERE tick>=?", [since_tick]
        if recipient:
            sql += " AND recipient=?"
            params.append(recipient)
        if sender:
            sql += " AND sender=?"
            params.append(sender)
        if types:
            sql += " AND type IN (" + ",".join("?" * len(types)) + ")"
            params += list(types)
        rows = self.db._fetchall(sql + " ORDER BY tick DESC, created_at DESC LIMIT ?", (*params, limit))
        for r in rows:
            r["body"] = json.loads(r.pop("body_json"))
            r["refs"] = json.loads(r.pop("refs_json"))
        return rows

    # ---- decisions ----
    def record_decision(self, proposer: str, title: str, kind: str, cost_usd: float, delta_nev: float | None,
                        memo: dict, approvers: list[str], votes: dict, status: str, actions: list, tick: int,
                        decision_id: str | None = None) -> str:
        did = decision_id or _id("dec")
        self.db._execute(
            "INSERT INTO org_decisions (decision_id, proposer, title, kind, cost_usd, delta_nev, memo_json, approvers_json, "
            "votes_json, status, actions_json, tick, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT (decision_id) DO UPDATE SET proposer=excluded.proposer, title=excluded.title, kind=excluded.kind, "
            "cost_usd=excluded.cost_usd, delta_nev=excluded.delta_nev, memo_json=excluded.memo_json, approvers_json=excluded.approvers_json, "
            "votes_json=excluded.votes_json, status=excluded.status, actions_json=excluded.actions_json, tick=excluded.tick, "
            "created_at=excluded.created_at",
            (did, proposer, title[:160], kind, cost_usd, delta_nev, json.dumps(memo), json.dumps(approvers),
             json.dumps(votes), status, json.dumps(actions), tick, _now()))
        return did

    def decisions(self, limit: int = 50, status: str | None = None) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM org_decisions", []
        if status:
            sql += " WHERE status=?"
            params.append(status)
        rows = self.db._fetchall(sql + " ORDER BY tick DESC, created_at DESC LIMIT ?", (*params, limit))
        for r in rows:
            for k in ("memo", "approvers", "votes", "actions"):
                r[k] = json.loads(r.pop(k + "_json"))
        return rows

    # ---- attention (5 s pulse output) ----
    def raise_attention(self, key: str, org: str, severity: str, kind: str, summary: str, tick: int) -> bool:
        """Deduped by key. Returns True only when the item is new (or was handled and re-opened)."""
        row = self.db._fetchone("SELECT status FROM org_attention WHERE item_id=?", (key,))
        if row and row["status"] == "open":
            return False
        self.db._execute(
            "INSERT INTO org_attention (item_id, org, severity, kind, summary, tick, status, created_at) VALUES (?,?,?,?,?,?,'open',?) "
            "ON CONFLICT (item_id) DO UPDATE SET status='open', severity=excluded.severity, summary=excluded.summary, tick=excluded.tick",
            (key, org, severity, kind, summary[:240], tick, _now()))
        return True

    def attention(self, org: str | None = None, status: str = "open") -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM org_attention WHERE status=?", [status]
        if org:
            sql += " AND org=?"
            params.append(org)
        return self.db._fetchall(sql + " ORDER BY tick DESC", tuple(params))

    def handle_attention(self, item_id: str) -> None:
        self.db._execute("UPDATE org_attention SET status='handled' WHERE item_id=?", (item_id,))
