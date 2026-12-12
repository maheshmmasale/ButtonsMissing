"""Append-only, hash-chained audit log of every agent run. Written by the harness only.

Why a separate sink
  * Agents (Claude) never read it: the model sees only the compact summary the orchestrator
    builds, it has no tools, and no /query route exposes `agent_audit`
    (test_audit_not_exposed_via_api). On PostgreSQL, also REVOKE SELECT from any agent role.
  * It is for rare human validation checks, so it records everything needed to re-check
    a decision offline: the full summary sent, every candidate proposal with its full spec,
    the raw model text, token usage and cost, the choice, and the dispatch result.

Tamper evidence
  Each row stores sha256(prev_hash + canonical_json(record)). `verify` recomputes the chain,
  so an edited, inserted or deleted row breaks every later hash.

Usage (operators only):
  python -m ground_segment.audit verify            # chain + decision consistency checks
  python -m ground_segment.audit tail -n 20        # last records (redacted)
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any

from .log import log_event

GENESIS = "0" * 64
SECRET_KEYS = re.compile(
    r"(api[_-]?key|token|secret|password|authorization|x-api-key)", re.IGNORECASE
)
SECRET_VALUES = re.compile(
    r"\b(sr-[A-Za-z0-9._-]{8,}|sk-ant-[A-Za-z0-9._-]{8,}|wst-[A-Za-z0-9._-]{8,})"
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_audit (
    audit_id   {pk},
    ts         TEXT NOT NULL,
    component  TEXT NOT NULL,
    kind       TEXT NOT NULL,
    record_json TEXT NOT NULL,
    prev_hash  TEXT NOT NULL,
    hash       TEXT NOT NULL UNIQUE
)
"""


def redact(value: Any) -> Any:
    """Strip credentials before anything is persisted (keys by name, tokens by shape)."""
    if isinstance(value, dict):
        return {
            k: (
                "[REDACTED]"
                if SECRET_KEYS.search(str(k))
                and not (str(k).endswith("_tokens") and type(v) is int)
                else redact(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return SECRET_VALUES.sub("[REDACTED]", value)
    return value


def canonical(record: dict[str, Any]) -> str:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), default=str)


def chain_hash(prev_hash: str, record_json: str) -> str:
    return hashlib.sha256((prev_hash + record_json).encode("utf-8")).hexdigest()


class AuditLog:
    def __init__(self, store) -> None:
        self.store = store
        pk = (
            "BIGSERIAL PRIMARY KEY"
            if getattr(store, "is_postgres", False)
            else "INTEGER PRIMARY KEY AUTOINCREMENT"
        )
        store._execute(SCHEMA.format(pk=pk))

    def _last_hash(self) -> str:
        row = self.store._fetchone(
            "SELECT hash FROM agent_audit ORDER BY audit_id DESC LIMIT 1"
        )
        return row["hash"] if row else GENESIS

    def append(self, component: str, kind: str, record: dict[str, Any]) -> str:
        """Single writer (one supervisor), so read-last-then-insert is safe; UNIQUE(hash) fences races."""
        body = canonical(redact(record))
        prev = self._last_hash()
        digest = chain_hash(prev, body)
        self.store._execute(
            "INSERT INTO agent_audit (ts, component, kind, record_json, prev_hash, hash) VALUES (?, ?, ?, ?, ?, ?)",
            (
                datetime.now(timezone.utc).isoformat(),
                component,
                kind,
                body,
                prev,
                digest,
            ),
        )
        # Mirror a pointer (not the payload) to stdout -> Log Analytics, outside the agents' reach.
        log_event("audit", kind, source=component, hash=digest[:16])
        return digest

    def rows(self, limit: int = 0) -> list[dict[str, Any]]:
        sql = "SELECT audit_id, ts, component, kind, record_json, prev_hash, hash FROM agent_audit ORDER BY audit_id"
        rows = self.store._fetchall(sql)
        return rows[-limit:] if limit else rows


def verify(store) -> dict[str, Any]:
    """Recompute the hash chain and re-check every decision record. Returns a report."""
    log = AuditLog(store)
    prev, problems, counts = GENESIS, [], {}
    for row in log.rows():
        counts[row["kind"]] = counts.get(row["kind"], 0) + 1
        if row["prev_hash"] != prev:
            problems.append(
                f"audit_id {row['audit_id']}: prev_hash breaks the chain (row deleted or reordered)"
            )
        if chain_hash(row["prev_hash"], row["record_json"]) != row["hash"]:
            problems.append(
                f"audit_id {row['audit_id']}: hash mismatch (record edited)"
            )
        prev = row["hash"]
        if row["kind"] == "decision":
            problems += [
                f"audit_id {row['audit_id']}: {p}"
                for p in check_decision(json.loads(row["record_json"]))
            ]
    return {
        "ok": not problems,
        "rows": sum(counts.values()),
        "by_kind": counts,
        "problems": problems,
    }


def check_decision(rec: dict[str, Any]) -> list[str]:
    """Offline consistency of one orchestrator decision."""
    out = []
    offered = {c.get("id") for c in rec.get("candidates", [])}
    choice = (rec.get("decision") or {}).get("choice")
    if (
        rec.get("result") == "review_only"
        and rec.get("summary", {}).get("advisory_only")
        and not offered
    ):
        offered.add("REVIEW")
    if choice not in offered | {"WAIT"}:
        out.append(f"choice {choice!r} was not an offered candidate")
    if rec.get("result") == "enqueued" and choice == "WAIT":
        out.append("enqueued a mission on WAIT")
    for c in rec.get("candidates", []):
        if c.get("max_cost_usd", 0) > (rec.get("summary") or {}).get(
            "cash", float("inf")
        ):
            out.append(f"candidate {c.get('id')} offered above verified cash")
        acts = [
            a
            for s in (c.get("spec") or {}).get("steps", [])
            for a in s.get("actions", [])
        ]
        if any(
            a.get("kind") == "launch_transit" and a.get("weather_override")
            for a in acts
        ):
            out.append(f"candidate {c.get('id')} offered weather_override")
    call = rec.get("model_call")
    if call and call.get("cost_microusd", 0) > call.get(
        "reserved_microusd", float("inf")
    ):
        out.append("model cost exceeded its reservation")
    return out


if __name__ == "__main__":
    import argparse

    from .config import load_settings
    from .db import GroundStore

    ap = argparse.ArgumentParser()
    ap.add_argument("command", choices=("verify", "tail"))
    ap.add_argument("-n", type=int, default=20)
    args = ap.parse_args()
    s = load_settings()
    db = GroundStore(s.database_url, s.db_path)
    if args.command == "verify":
        print(json.dumps(verify(db), indent=2))
    else:
        for r in AuditLog(db).rows(args.n):
            print(
                r["audit_id"],
                r["ts"],
                r["component"],
                r["kind"],
                r["hash"][:12],
                r["record_json"][:300],
            )
    db.close()
