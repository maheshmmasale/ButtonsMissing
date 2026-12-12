"""Durable mission state machines that advance only on verified stream packets.

A mission is an ordered list of steps (e.g. pad_build -> fueling -> launch ->
arrival -> deploy). All state lives in the database (tables `missions`,
`mission_verifications`, `mission_log`), never in process memory, so a killed
process resumes at the last verified state without re-issuing orders.

Step lifecycle (one step in flight per mission):

  ENQUEUE         record the stream baseline (epoch, seq, tick); no action yet
  SENT            enqueue the step's directive under a deterministic
                  idempotency key (idempotent), wait for the control loop to
                  submit it, then for a matching action_receipt
  AWAIT_EVIDENCE  (optional) wait for a flight_playback / assay_discovery /
                  event packet that proves the outcome
  -> next step, or DONE

RECEIPT MATCHING RULE. action_receipt packets do not echo the idempotency key
(/docs/protocol 5.1), so a receipt verifies a step iff ALL hold:
  1. it is on the stream after the step's baseline (epoch, seq) and the
     directive has been submitted (status SUBMITTED);
  2. its idempotency_key equals the step's key if the server ever sends one,
     else the step's `receipt.contains` strings all appear in
     summary + created_id, else (no `receipt` spec) an id/node/spaceport
     value of the step's actions appears there (wire.receipt_matches_actions);
  3. it has not already verified another step (unique per packet and role).
Evidence packets use the same baseline, equality `match` on the packet data
and the same one-packet-one-step rule.

FAILURE POLICY (no duplicate orders, no unbounded spend):
  * receipt ok=false  -> the order did not execute: retry under a NEW key up
    to `max_attempts` (default 1 = none), then BLOCK;
  * no receipt / evidence within the timeout, rejected directive, or an
    evidence packet that matches but is not a success -> BLOCK. A timeout is
    ambiguous (the order may have run), so it is never re-sent automatically.
A BLOCKED mission needs `unblock()` by a human or the orchestrator.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

import hashlib
import re

from astrokit import wire

from .db import GroundStore
from .log import log_event

LOCK_ORPHAN_S = 60
EVIDENCE_KINDS = ("flight_playback", "assay_discovery", "event")
DEFAULT_RECEIPT_TIMEOUT_TICKS = 16  # the server retains only 16 ticks of stream
DEFAULT_EVIDENCE_TIMEOUT_TICKS = 64

SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS missions (
        mission_id     TEXT    PRIMARY KEY,
        spec_json      TEXT    NOT NULL,
        status         TEXT    NOT NULL DEFAULT 'RUNNING',
        step_index     INTEGER NOT NULL DEFAULT 0,
        phase          TEXT    NOT NULL DEFAULT 'ENQUEUE',
        attempt        INTEGER NOT NULL DEFAULT 0,
        baseline_epoch INTEGER NOT NULL DEFAULT 0,
        baseline_seq   INTEGER NOT NULL DEFAULT 0,
        baseline_tick  INTEGER NOT NULL DEFAULT 0,
        ref_tick       INTEGER,
        last_error     TEXT    NOT NULL DEFAULT '',
        created_at     TEXT    NOT NULL,
        updated_at     TEXT    NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mission_verifications (
        mission_id   TEXT    NOT NULL,
        step_index   INTEGER NOT NULL,
        attempt      INTEGER NOT NULL,
        role         TEXT    NOT NULL,
        stream_epoch INTEGER NOT NULL,
        seq          INTEGER NOT NULL,
        tick         INTEGER NOT NULL,
        kind         TEXT    NOT NULL,
        detail_json  TEXT    NOT NULL,
        created_at   TEXT    NOT NULL,
        PRIMARY KEY (mission_id, step_index, attempt, role)
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_mission_verif_packet
        ON mission_verifications (stream_epoch, seq, role)
    """,
    """
    CREATE TABLE IF NOT EXISTS mission_log (
        mission_id TEXT    NOT NULL,
        step_index INTEGER NOT NULL,
        attempt    INTEGER NOT NULL,
        phase      TEXT    NOT NULL,
        tick       INTEGER NOT NULL,
        detail     TEXT    NOT NULL DEFAULT '',
        created_at TEXT    NOT NULL,
        PRIMARY KEY (mission_id, step_index, attempt, phase)
    )
    """,
]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_spec(spec: dict[str, Any]) -> list[str]:
    """Problems with a mission spec (empty when valid). Checked before anything is stored."""
    steps = spec.get("steps") if isinstance(spec, dict) else None
    if not isinstance(steps, list) or not steps:
        return ["spec.steps must be a non-empty list"]
    problems: list[str] = []
    seen: set[str] = set()
    for i, st in enumerate(steps):
        name = st.get("name") if isinstance(st, dict) else None
        if not name or not isinstance(name, str):
            problems.append(f"step {i} has no name")
            continue
        if name in seen:
            problems.append(f"duplicate step name {name!r}")
        seen.add(name)
        actions, ev = st.get("actions") or [], st.get("evidence")
        if not actions and not ev:
            problems.append(f"step {name!r} needs actions and/or evidence")
        if actions:
            problems += [f"step {name!r}: {p}" for p in wire.validate_actions(actions)]
        if ev is not None:
            if ev.get("kind") not in EVIDENCE_KINDS:
                problems.append(f"step {name!r}: evidence.kind must be one of {EVIDENCE_KINDS}")
            if not ev.get("match"):
                problems.append(f"step {name!r}: evidence.match is required (else any packet would verify)")
        if int(st.get("max_attempts", 1)) < 1:
            problems.append(f"step {name!r}: max_attempts must be >= 1")
    return problems


def _fields_match(data: dict[str, Any], want: dict[str, Any]) -> bool:
    return all(k in data and data[k] == v for k, v in want.items())


class MissionEngine:
    """Advances DB-persisted missions from verified packets. Single-writer: one instance per store."""

    def __init__(self, store: GroundStore) -> None:
        self.store = store
        for stmt in SCHEMA_STATEMENTS:
            store._execute(stmt)

    # ------------------------------------------------------------ helpers
    def _insert_ignore(self, table: str, row: dict[str, Any]) -> None:
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        if self.store.is_postgres:
            sql = f"INSERT INTO {table} ({cols}) VALUES ({marks}) ON CONFLICT DO NOTHING"
        else:
            sql = f"INSERT OR IGNORE INTO {table} ({cols}) VALUES ({marks})"
        self.store._execute(sql, tuple(row.values()))

    def _cursor(self) -> tuple[int, int, int]:
        c = self.store.get_cursor()
        return int(c["stream_epoch"]), int(c["last_seq"]), int(c["last_tick"])

    def _update(self, mission_id: str, **fields: Any) -> None:
        fields["updated_at"] = _now()
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.store._execute(f"UPDATE missions SET {sets} WHERE mission_id = ?", (*fields.values(), mission_id))

    def _log(self, m: dict[str, Any], phase: str, tick: int, detail: str = "", level: str = "info") -> None:
        self._insert_ignore(
            "mission_log",
            {
                "mission_id": m["mission_id"],
                "step_index": m["step_index"],
                "attempt": m["attempt"],
                "phase": phase,
                "tick": tick,
                "detail": detail[:500],
                "created_at": _now(),
            },
        )
        log_event(
            "missions",
            "mission_" + phase.lower(),
            level=level,
            mission_id=m["mission_id"],
            step_index=m["step_index"],
            attempt=m["attempt"],
            tick=tick,
            detail=detail[:500],
        )

    @staticmethod
    def step_key(mission_id: str, step_index: int, step_name: str, attempt: int) -> str:
        return wire.idempotency_key(mission_id, f"{step_index:02d}-{step_name}", attempt)

    # ------------------------------------------------------------ captured ids + per-step approval
    # A step may `capture` its receipt's created_id into a mission variable ({"var": "BP", "prefix": "bp"});
    # later steps use "{BP}" in actions / receipt.contains (never inside program `source`). A step with
    # `approval: true` waits in ENQUEUE until a named human approves THAT step's exact resolved actions.
    _VAR = re.compile(r"\{([A-Z][A-Z0-9_]*)\}")

    def variables(self, mission_id: str) -> dict[str, str]:
        return dict((self.store.get_cache("mission_vars:" + mission_id) or {}).get("data") or {})

    def resolve_step(self, mission_id: str, step: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """(step with {VAR}s filled from captured ids, names still missing). Program sources are untouched."""
        vals = self.variables(mission_id)
        missing: set[str] = set()

        def fill(obj: Any, key: str = "") -> Any:
            if isinstance(obj, dict):
                return {k: fill(v, k) for k, v in obj.items()}
            if isinstance(obj, list):
                return [fill(v, key) for v in obj]
            if isinstance(obj, str) and key != "source":
                for name in self._VAR.findall(obj):
                    if name in vals:
                        obj = obj.replace("{%s}" % name, vals[name])
                    else:
                        missing.add(name)
            return obj

        out = dict(step)
        for field in ("actions", "receipt", "evidence", "refusal_contains"):
            if field in step:
                out[field] = fill(step[field], field)
        return out, sorted(missing)

    @staticmethod
    def actions_sha(actions: list[dict[str, Any]]) -> str:
        return hashlib.sha256(json.dumps(actions, sort_keys=True).encode()).hexdigest()

    def approve_step(self, mission_id: str, step_index: int, actor: str, chain: bool = False) -> dict[str, Any]:
        """Named human approval of the CURRENT step's exact resolved actions (audited; an audit failure
        refuses the approval). chain=True also pre-approves the step's `preapprove` list (the post-orbit
        deploy + FDIR bind at launch approval), bound to their action templates, whose only variables are
        ids the engine itself captures from receipts."""
        m = self.get_mission(mission_id)
        if m is None:
            raise ValueError("unknown mission")
        if not actor.strip():
            raise ValueError("approver name required")
        if m["status"] != "RUNNING" or m["phase"] != "ENQUEUE" or m["step_index"] != step_index:
            raise ValueError(f"step {step_index} is not the step awaiting approval "
                             f"(mission at step {m['step_index']}, phase {m['phase']}, status {m['status']})")
        step = m["spec"]["steps"][step_index]
        if not step.get("approval"):
            raise ValueError(f"step {step['name']} does not take an approval")
        resolved, missing = self.resolve_step(mission_id, step)
        if missing:
            raise ValueError(f"step {step['name']} still needs captured id(s) {missing}")
        record = {"actor": actor.strip(), "epoch": self._cursor()[0], "attempt": m["attempt"], "actions_sha": self.actions_sha(resolved["actions"]),
                  "step": step["name"], "at": _now()}
        pre: list[tuple[int, dict[str, Any]]] = []
        if chain:
            if (m["spec"].get("name") != "orbit-payload" or step["name"] != "launch"
                    or step.get("preapprove") != ["kit_deploy", "bind_payload_fdir"]):
                raise ValueError("chain pre-approval is only for an orbit-payload launch (kit_deploy + bind_payload_fdir)")
            names = [s["name"] for s in m["spec"]["steps"]]
            for name in step.get("preapprove") or []:
                if name not in names or names.index(name) <= step_index:
                    raise ValueError(f"preapprove must name a later step, got {name}")
                j = names.index(name)
                pre.append((j, {"actor": actor.strip(), "epoch": record["epoch"], "attempt": 0, "step": name,
                                "preapproved_with": step["name"], "at": _now(),
                                "template_sha": self.actions_sha(m["spec"]["steps"][j]["actions"])}))
        from .audit import AuditLog

        try:
            audit = AuditLog(self.store)
            audit.append("operator", "step_approval", {"mission_id": mission_id, "step_index": step_index, **record})
            for j, rec in pre:
                audit.append("operator", "step_preapproval", {"mission_id": mission_id, "step_index": j, **rec})
        except Exception as exc:
            raise ValueError(f"approval not recorded: audit write failed ({type(exc).__name__}: {exc})") from exc
        self.store.set_cache(f"step_approval:{mission_id}:{step_index}:{m['attempt']}", record)
        for j, rec in pre:
            self.store.set_cache(f"step_approval:{mission_id}:{j}:0", rec)
        self._log(m, "STEP_APPROVED", self._cursor()[2], f"step {step_index} ({step['name']}) approved by {record['actor']}"
                  + (f"; pre-approved {[r['step'] for _, r in pre]}" if pre else ""))
        return {"mission_id": mission_id, "step_index": step_index, "step": step["name"],
                "actions": [{k: v for k, v in a.items() if k != "source"} for a in resolved["actions"]],
                "preapproved": [r["step"] for _, r in pre], **record}

    def _approved(self, m: dict[str, Any], step_index: int, resolved: dict[str, Any]) -> bool:
        rec = (self.store.get_cache(f"step_approval:{m['mission_id']}:{step_index}:{m['attempt']}") or {}).get("data")
        if not rec or rec.get("epoch") != self._cursor()[0]:
            return False
        if rec.get("actions_sha"):
            return rec["actions_sha"] == self.actions_sha(resolved["actions"])
        # pre-approved with an earlier step: bound to the action template; only engine-captured ids vary
        return rec.get("template_sha") == self.actions_sha(m["spec"]["steps"][step_index]["actions"])

    def _capture_problem(self, m: dict[str, Any], cap: dict[str, Any], created: str) -> str:
        """A `new_assembly` capture must be an assembly this receipt created: never the launcher, never one
        named earlier in the mission or already captured, never one seen in telemetry before this step began."""
        if not cap.get("new_assembly"):
            return ""
        spec = m["spec"]
        if created == spec.get("assembly_id"):
            return "it is the launcher itself"
        earlier = json.dumps([st.get("actions") for st in spec["steps"][: m["step_index"]]])
        if f'"{created}"' in earlier or created in self.variables(m["mission_id"]).values():
            return "it is an assembly named earlier in this mission"
        rows = self.store._fetchall(
            "SELECT payload_json FROM stream_packets WHERE kind = 'telemetry_pulse' AND stream_epoch = ? AND seq <= ? "
            "ORDER BY seq DESC LIMIT 200",
            (m["baseline_epoch"], m["baseline_seq"]),
        )
        for r in rows:
            try:
                assemblies = json.loads(r["payload_json"]).get("assemblies") or []
            except (TypeError, ValueError):
                continue
            if any(a.get("assembly_id") == created for a in assemblies):
                return "it already existed before this deploy step"
        return ""

    def _void_preapprovals(self, m: dict[str, Any], tick: int, why: str) -> int:
        """Drop template pre-approvals of later steps (they must then be approved explicitly)."""
        n = 0
        for j in range(m["step_index"] + 1, len(m["spec"]["steps"])):
            key = f"step_approval:{m['mission_id']}:{j}:0"
            rec = (self.store.get_cache(key) or {}).get("data") or {}
            if rec.get("template_sha"):
                self.store.set_cache(key, {"voided": why, "at": _now()})
                n += 1
        if n:
            self._log(m, "PREAPPROVALS_VOIDED", tick, f"{n} pre-approval(s) voided: {why}")
        return n

    def confirm_capture(self, mission_id: str, var: str, value: str, actor: str) -> dict[str, Any]:
        """Named human accepts a rejected capture's exact id (never the launcher). Audited; later steps still
        need explicit approvals (their pre-approvals were voided)."""
        m = self.get_mission(mission_id)
        sus = (self.store.get_cache(f"capture_suspect:{mission_id}") or {}).get("data") or {}
        if m is None or m["status"] != "BLOCKED" or not sus or sus.get("var") != var:
            raise ValueError("no rejected capture awaiting confirmation for this mission/var")
        if not actor.strip():
            raise ValueError("approver name required")
        if value != sus["value"]:
            raise ValueError(f"confirm the receipt's id {sus['value']!r} exactly")
        if value == m["spec"].get("assembly_id"):
            raise ValueError("the launcher can never be the deployed payload assembly")
        rec = {"var": var, "value": value, "actor": actor.strip(), "why_rejected": sus.get("why"), "at": _now()}
        from .audit import AuditLog

        try:
            AuditLog(self.store).append("operator", "capture_confirmed", {"mission_id": mission_id, **rec})
        except Exception as exc:
            raise ValueError(f"confirmation not recorded: audit write failed ({type(exc).__name__}: {exc})") from exc
        self.store.set_cache(f"capture_confirmed:{mission_id}:{sus['step_index']}", rec)
        self.store.set_cache(f"capture_suspect:{mission_id}", {})
        self.unblock(mission_id)
        return rec

    def claim_lock(self, key: str, mission_id: str) -> str:
        """Atomic first-writer-wins lock row; returns the holder. A holder mission that is DONE or gone is replaced."""
        self._insert_ignore("kv_cache", {"cache_key": key, "value_json": json.dumps({"mission_id": mission_id}),
                                         "updated_at": _now()})
        row = self.store._fetchone("SELECT value_json, updated_at FROM kv_cache WHERE cache_key = ?", (key,))
        holder = json.loads(row["value_json"]).get("mission_id") if row else ""
        if holder and holder != mission_id:
            hm = self.get_mission(holder)
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(str(row["updated_at"]))).total_seconds()
            # A holder whose mission was never created (e.g. refused by manual review) frees the lock after
            # LOCK_ORPHAN_S; within that window it still holds, closing the claim -> create race.
            if (hm is not None and hm["status"] == "DONE") or (hm is None and age > LOCK_ORPHAN_S):
                self.store._execute("UPDATE kv_cache SET value_json = ?, updated_at = ? WHERE cache_key = ? AND value_json = ?",
                                    (json.dumps({"mission_id": mission_id}), _now(), key, row["value_json"]))
                row = self.store._fetchone("SELECT value_json FROM kv_cache WHERE cache_key = ?", (key,))
                holder = json.loads(row["value_json"]).get("mission_id")
        return holder

    # ------------------------------------------------------------ public API
    def create_mission(self, mission_id: str, spec: dict[str, Any]) -> dict[str, Any]:
        """Persist a mission (idempotent on mission_id; an existing mission is returned unchanged)."""
        problems = validate_spec(spec)
        if not mission_id or problems:
            raise ValueError("invalid mission: " + "; ".join(problems or ["mission_id is required"]))
        now = _now()
        self._insert_ignore(
            "missions",
            {"mission_id": mission_id, "spec_json": json.dumps(spec), "created_at": now, "updated_at": now},
        )
        m = self.get_mission(mission_id)
        assert m is not None
        return m

    def get_mission(self, mission_id: str) -> dict[str, Any] | None:
        row = self.store._fetchone("SELECT * FROM missions WHERE mission_id = ?", (mission_id,))
        if row:
            row["spec"] = json.loads(row.pop("spec_json"))
        return row

    def list_missions(self, status: str = "") -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM missions", ()
        if status:
            sql, params = sql + " WHERE status = ?", (status,)
        rows = self.store._fetchall(sql + " ORDER BY created_at ASC", params)
        for r in rows:
            r["spec"] = json.loads(r.pop("spec_json"))
        return rows

    def verifications(self, mission_id: str) -> list[dict[str, Any]]:
        return self.store._fetchall(
            "SELECT * FROM mission_verifications WHERE mission_id = ? ORDER BY step_index, attempt, role",
            (mission_id,),
        )

    def unblock(self, mission_id: str) -> None:
        """Human/orchestrator decision to continue a BLOCKED mission; timeouts restart from now."""
        _, _, tick = self._cursor()
        self._update(mission_id, status="RUNNING", last_error="", ref_tick=tick)

    def resume(self) -> list[dict[str, Any]]:
        """Call once at process start: log where each unfinished mission continues from."""
        resumed = []
        for m in self.list_missions("RUNNING") + self.list_missions("BLOCKED"):
            self._void_preapprovals(m, self._cursor()[2], "process restart")
        for m in self.list_missions("RUNNING"):
            ver = self.verifications(m["mission_id"])
            last = ver[-1] if ver else None
            self._log(
                m,
                "RESUMED",
                self._cursor()[2],
                f"phase={m['phase']} last_verified="
                + (f"step{last['step_index']}/{last['role']}@epoch{last['stream_epoch']}:seq{last['seq']}" if last else "none"),
            )
            resumed.append(m)
        return resumed

    def step_all(self) -> int:
        """One pass over every RUNNING mission; returns the number of state transitions made."""
        n = 0
        for m in self.list_missions("RUNNING"):
            for _ in range(8):  # a step may chain (e.g. receipt then evidence already on the stream)
                if not self._advance(m["mission_id"]):
                    break
                n += 1
        return n

    # ------------------------------------------------------------ state machine
    def _advance(self, mission_id: str) -> bool:
        m = self.get_mission(mission_id)
        if m is None or m["status"] != "RUNNING":
            return False
        step, missing = self.resolve_step(mission_id, m["spec"]["steps"][m["step_index"]])
        epoch, seq, tick = self._cursor()
        phase = m["phase"]

        if phase == "ENQUEUE":
            if step.get("actions") and missing:
                return self._block(m, tick, f"missing captured id(s) {missing} for step {step['name']}")
            if step.get("approval") and not self._approved(m, m["step_index"], step):
                flag = f"await_approval_logged:{mission_id}:{m['step_index']}:{m['attempt']}"
                if not self.store.get_cache(flag):
                    self.store.set_cache(flag, True)
                    self._log(m, "AWAIT_APPROVAL", tick, f"step {m['step_index']} ({step['name']}) needs a named approval")
                return False
            nxt = "SENT" if step.get("actions") else "AWAIT_EVIDENCE"
            self._update(
                mission_id,
                phase=nxt,
                baseline_epoch=epoch,
                baseline_seq=seq,
                baseline_tick=tick,
                ref_tick=None if nxt == "SENT" else tick,
            )
            self._log({**m, "phase": nxt}, nxt, tick, f"baseline=epoch{epoch}:seq{seq} step={step['name']}")
            return True

        if phase == "SENT":
            return self._advance_sent(m, step, tick)
        if phase == "AWAIT_EVIDENCE":
            return self._advance_evidence(m, step, tick)
        return False

    def _after(self, m: dict[str, Any]) -> tuple[str, tuple[int, ...]]:
        return (
            "(stream_epoch > ? OR (stream_epoch = ? AND seq > ?))",
            (m["baseline_epoch"], m["baseline_epoch"], m["baseline_seq"]),
        )

    def _claim(self, m: dict[str, Any], role: str, epoch: int, seq: int, tick: int, kind: str, detail: dict[str, Any]) -> bool:
        """Record a packet as this step's proof. False if another step already owns that packet."""
        self._insert_ignore(
            "mission_verifications",
            {
                "mission_id": m["mission_id"],
                "step_index": m["step_index"],
                "attempt": m["attempt"],
                "role": role,
                "stream_epoch": epoch,
                "seq": seq,
                "tick": tick,
                "kind": kind,
                "detail_json": json.dumps(detail),
                "created_at": _now(),
            },
        )
        mine = self._own_verification(m, role)
        return mine is not None and (mine["stream_epoch"], mine["seq"]) == (epoch, seq)

    def _own_verification(self, m: dict[str, Any], role: str) -> dict[str, Any] | None:
        return self.store._fetchone(
            "SELECT * FROM mission_verifications WHERE mission_id = ? AND step_index = ? AND attempt = ? AND role = ?",
            (m["mission_id"], m["step_index"], m["attempt"], role),
        )

    def _block(self, m: dict[str, Any], tick: int, reason: str) -> bool:
        steps = (m.get("spec") or {}).get("steps") or []
        step = steps[m["step_index"]] if 0 <= m.get("step_index", -1) < len(steps) else {}
        if step.get("fail_hint") and reason.startswith(("receipt_failed", "receipt_timeout")):
            reason = f"{reason} | hint: {step['fail_hint']}"
        self._update(m["mission_id"], status="BLOCKED", last_error=reason[:500])
        self._log(m, "BLOCKED", tick, reason, level="error")
        return True

    def _finish_step(self, m: dict[str, Any], tick: int) -> bool:
        last = m["step_index"] + 1 >= len(m["spec"]["steps"])
        if last:
            self._update(m["mission_id"], status="DONE", phase="DONE", ref_tick=None)
            self._log(m, "DONE", tick, "all steps verified")
        else:
            self._update(m["mission_id"], step_index=m["step_index"] + 1, phase="ENQUEUE", attempt=0, ref_tick=None)
            self._log(m, "STEP_VERIFIED", tick, f"step {m['step_index']} ({m['spec']['steps'][m['step_index']]['name']}) verified")
        return True

    def _advance_sent(self, m: dict[str, Any], step: dict[str, Any], tick: int) -> bool:
        key = self.step_key(m["mission_id"], m["step_index"], step["name"], m["attempt"])
        d = self.store._fetchone("SELECT status, last_error FROM action_directives WHERE idempotency_key = ?", (key,))
        if d is None:
            # Safe to repeat after a crash: same key, INSERT OR IGNORE.
            self.store.enqueue_directive(
                idempotency_key=key,
                actions=step["actions"],
                mission_id=m["mission_id"],
                step_name=step["name"],
                min_tick=int(step.get("min_tick", 0)),
                require_weather=step.get("require_weather", ""),
                require_assembly_id=step.get("require_assembly_id", ""),
                require_link_tier=step.get("require_link_tier", ""),
            )
            return True
        if d["status"] == "FAILED":
            return self._block(m, tick, f"directive_rejected: {d['last_error']}")
        if d["status"] != "SUBMITTED":
            return False  # held by weather/tick/pass conditions, or awaiting the control loop

        if m["ref_tick"] is None:
            self._update(m["mission_id"], ref_tick=tick)
            m["ref_tick"] = tick
        done = self._own_verification(m, "receipt")
        if done is None:
            clause, params = self._after(m)
            rows = self.store._fetchall(
                f"SELECT * FROM action_receipts WHERE {clause} ORDER BY stream_epoch, seq", params
            )
            if m["mission_id"].startswith("swarm-") or step.get("approval"):
                sent = self.store.get_cache("dispatch:" + key)
                rows = [r for r in rows if sent and r["stream_epoch"] == m["baseline_epoch"]
                        and r["seq"] > sent["data"]]
            for r in rows:
                data = json.loads(r["payload_json"])
                if not self._receipt_matches(step, key, data):
                    continue
                if self._claim(m, "receipt", r["stream_epoch"], r["seq"], r["tick"], "action_receipt", data):
                    done = self._own_verification(m, "receipt")
                    break
        if done is None:
            limit = int(step.get("receipt_timeout_ticks", DEFAULT_RECEIPT_TIMEOUT_TICKS))
            if tick - int(m["ref_tick"]) > limit:
                return self._block(
                    m, tick, f"receipt_timeout after {limit} ticks: outcome unknown, not re-sending (could duplicate the order)"
                )
            return False

        data = json.loads(done["detail_json"])
        if not data.get("ok"):
            if m["attempt"] + 1 < int(step.get("max_attempts", 1)):
                self._update(m["mission_id"], attempt=m["attempt"] + 1, phase="ENQUEUE", ref_tick=None)
                self._log(m, "RETRY", tick, f"receipt ok=false ({data.get('summary', '')}); new key for attempt {m['attempt'] + 1}")
                return True
            return self._block(m, tick, f"receipt_failed: {data.get('summary', '')}")
        cap = step.get("capture")
        if cap:
            created = str(data.get("created_id") or "")
            if not created.startswith(cap.get("prefix", "")):
                return self._block(m, tick, f"capture_failed: receipt created_id {created!r} is not {cap.get('prefix')}-* for {cap['var']}")
            problem = self._capture_problem(m, cap, created)
            if problem:
                confirmed = (self.store.get_cache(f"capture_confirmed:{m['mission_id']}:{m['step_index']}") or {}).get("data") or {}
                if not (confirmed.get("value") == created and created != m["spec"].get("assembly_id")):
                    self._void_preapprovals(m, tick, f"capture of {cap['var']} rejected")
                    self.store.set_cache(f"capture_suspect:{m['mission_id']}", {"var": cap["var"], "value": created,
                                                                                "step_index": m["step_index"], "why": problem})
                    return self._block(m, tick, f"capture_rejected: {cap['var']}={created} ({problem}); nothing was bound. "
                                                f"A named human must confirm this id (POST /missions/{m['mission_id']}/captures/"
                                                f"{cap['var']}/confirm) and then approve the next step explicitly")
            vals = self.variables(m["mission_id"])
            vals[cap["var"]] = created
            self.store.set_cache("mission_vars:" + m["mission_id"], vals)
            self._log(m, "CAPTURED", tick, f"{cap['var']}={created}")
        if step.get("evidence"):
            self._update(m["mission_id"], phase="AWAIT_EVIDENCE", ref_tick=tick)
            self._log({**m, "phase": "AWAIT_EVIDENCE"}, "AWAIT_EVIDENCE", tick, f"receipt verified seq={done['seq']}")
            return True
        return self._finish_step(m, tick)

    @staticmethod
    def _receipt_matches(step: dict[str, Any], key: str, data: dict[str, Any]) -> bool:
        # A definitive server refusal that names this step (any of `refusal_contains`: blueprint, kit label,
        # program, assembly) is this step's receipt: it then BLOCKS with its summary instead of timing out as
        # "outcome unknown" (#121, live seq 4362). Refusals that don't name the step still never count.
        refusal = step.get("refusal_contains") or []
        if refusal and data.get("ok") is False and data.get("idempotency_key") is None:
            text = f"{data.get('summary') or ''} {data.get('created_id') or ''}"
            if any(s and s in text for s in refusal):
                return True
        spec = step.get("receipt")
        if spec and spec.get("contains") and data.get("idempotency_key") is None:
            text = f"{data.get('summary') or ''} {data.get('created_id') or ''}"
            return all(s in text for s in spec["contains"])
        return wire.receipt_matches_actions(key, step.get("actions") or [], data)

    def _advance_evidence(self, m: dict[str, Any], step: dict[str, Any], tick: int) -> bool:
        ev = step["evidence"]
        done = self._own_verification(m, "evidence")
        if done is None:
            clause, params = self._after(m)
            rows = self.store._fetchall(
                f"SELECT * FROM stream_packets WHERE kind = ? AND {clause} ORDER BY stream_epoch, seq",
                (ev["kind"], *params),
            )
            if (m["mission_id"].startswith("swarm-") or step.get("approval")) and step.get("actions"):
                key = self.step_key(m["mission_id"], m["step_index"], step["name"], m["attempt"])
                sent = self.store.get_cache("dispatch:" + key)
                rows = [r for r in rows if sent and r["stream_epoch"] == m["baseline_epoch"]
                        and r["seq"] > sent["data"]]
            for r in rows:
                data = json.loads(r["payload_json"])
                if not _fields_match(data, ev["match"]):
                    continue
                if self._claim(m, "evidence", r["stream_epoch"], r["seq"], r["tick"], ev["kind"], data):
                    done = self._own_verification(m, "evidence")
                    break
        if done is None:
            ref = m["ref_tick"] if m["ref_tick"] is not None else m["baseline_tick"]
            limit = int(ev.get("timeout_ticks", DEFAULT_EVIDENCE_TIMEOUT_TICKS))
            if tick - int(ref) > limit:
                return self._block(m, tick, f"evidence_timeout: no {ev['kind']} matching {ev['match']} within {limit} ticks")
            return False
        data = json.loads(done["detail_json"])
        if not _fields_match(data, ev.get("success") or {}):
            return self._block(m, tick, f"evidence_failed: {ev['kind']} seq={done['seq']} did not meet {ev.get('success')}")
        return self._finish_step(m, tick)


def launch_step(actions: list[dict[str, Any]], assembly_id: str, launch_phase: str = "ascent") -> dict[str, Any]:
    """Launch step verified by its receipt AND a successful flight_playback of `assembly_id`."""
    return {
        "name": "launch",
        "actions": actions,
        "evidence": {
            "kind": "flight_playback",
            "match": {"assembly_id": assembly_id, "phase": launch_phase},
            "success": {"outcome": "success"},
        },
    }


def standard_mission(
    *,
    pad_build: list[dict[str, Any]],
    fueling: list[dict[str, Any]],
    launch: list[dict[str, Any]],
    assembly_id: str,
    arrival_event: dict[str, Any],
    deploy: list[dict[str, Any]],
    launch_phase: str = "ascent",
) -> dict[str, Any]:
    """Spec for pad build -> fueling -> launch -> arrival -> deploy.

    launch is verified by its receipt AND a successful flight_playback of `assembly_id`;
    arrival has no action and advances on an `event` packet whose data fields equal `arrival_event`.
    """
    return {
        "name": "standard",
        "steps": [
            {"name": "pad_build", "actions": pad_build},
            {"name": "fueling", "actions": fueling},
            launch_step(launch, assembly_id, launch_phase),
            {"name": "arrival", "evidence": {"kind": "event", "match": arrival_event, "timeout_ticks": 400}},
            {"name": "deploy", "actions": deploy},
        ],
    }
