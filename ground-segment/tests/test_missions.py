"""Durable mission state machines: verified-packet advance, kill-and-resume, no duplicate orders."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from ground_segment.config import Settings
from ground_segment.control_loop import ControlLoop
from ground_segment.db import GroundStore
from ground_segment.missions import MissionEngine, standard_mission, validate_spec

SETTINGS = Settings(
    spacerace_api_url="https://sim.example.com",
    spacerace_api_token="sr-test",
    spacerace_site_gate="",
    database_url="",
    db_path="",
    host="127.0.0.1",
    port=8080,
    control_tick_seconds=0.0,
    internal_api_key="",
    anthropic_api_key="",
    durable_api_key="",
)

SPEC = standard_mission(
    pad_build=[{"kind": "build_pad", "spaceport_id": "earth_kourou"}],
    fueling=[{"kind": "fuel_assembly", "assembly_id": "asm1"}],
    launch=[{"kind": "launch_transit", "assembly_id": "asm1", "destination_node": "leo_return", "launch_azimuth_deg": 51.6}],
    assembly_id="asm1",
    arrival_event={"category": "arrival", "node_id": "leo_return"},
    deploy=[{"kind": "deploy_payload", "assembly_id": "asm1"}],
)
RECEIPTS = {
    "build_pad": "Pad built at earth_kourou",
    "fuel_assembly": "Fueled asm1 with 120 t",
    "launch_transit": "Launched asm1 -> leo_return (transit tr-1)",
    "deploy_payload": "Deployed payload from asm1",
}


class FakeGate:
    """Stands in for the sim: dedups by idempotency key like the real server, records every call."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.executed: dict[str, list[dict[str, Any]]] = {}
        self.pending_receipts: list[str] = []
        self.lose_response_once = False

    async def submit(self, idempotency_key: str, actions: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append(idempotency_key)
        dup = idempotency_key in self.executed
        if not dup:
            self.executed[idempotency_key] = actions
            self.pending_receipts.append(idempotency_key)
        if self.lose_response_once:
            self.lose_response_once = False
            raise ConnectionError("response lost after the order was accepted")
        return {"ok": True, "queued": 0 if dup else len(actions), "deduplicated": dup}


class World:
    """One 'process': store + engine + loop over a shared DB file and a shared fake sim."""

    def __init__(self, db: Path, gate: FakeGate, seqs: dict[str, int]) -> None:
        self.store = GroundStore(db_path=str(db))
        self.engine = MissionEngine(self.store)
        self.loop = ControlLoop(SETTINGS, self.store, object(), gate=gate, missions=self.engine)  # type: ignore[arg-type]
        self.gate, self.seqs = gate, seqs

    def packet(self, kind: str, data: dict[str, Any]) -> None:
        self.seqs["seq"] += 1
        self.seqs["tick"] += 1
        self.store.persist_packet(1, {"seq": self.seqs["seq"], "tick": self.seqs["tick"], "kind": kind, "data": data})

    def tick(self) -> None:
        """One second of the world: the sim executes accepted orders, then the loop runs."""
        for key in self.gate.pending_receipts:
            kind = self.gate.executed[key][0]["kind"]
            self.packet("action_receipt", {"ok": True, "summary": RECEIPTS[kind], "created_id": "x"})
            if kind == "launch_transit":
                self.packet("flight_playback", {"id": "flt-1", "assembly_id": "asm1", "phase": "ascent", "outcome": "success"})
        self.gate.pending_receipts.clear()
        m = self.engine.get_mission("m1")
        if m and m["step_index"] == 3 and m["phase"] == "AWAIT_EVIDENCE" and not self.seqs.get("arrived"):
            self.seqs["arrived"] = 1
            self.packet("event", {"category": "arrival", "node_id": "leo_return", "severity": "info"})
        self.packet("event", {"category": "noise", "message": "tick"})
        asyncio.run(self.loop.step_once())

    def kill(self) -> None:
        self.store.close()  # no graceful shutdown hook: all state must already be in the DB


def run_to_done(db: Path, kill_at: set[int], gate: FakeGate | None = None, max_iter: int = 60) -> tuple[FakeGate, list[str]]:
    gate = gate or FakeGate()
    seqs = {"seq": 0, "tick": 0}
    w = World(db, gate, seqs)
    w.engine.create_mission("m1", SPEC)
    phases: list[str] = []
    for i in range(max_iter):
        if i in kill_at:
            w.kill()
            w = World(db, gate, seqs)
            w.engine.resume()
        w.tick()
        m = w.engine.get_mission("m1")
        assert m is not None
        phases.append(f"{m['step_index']}:{m['phase']}")
        if m["status"] == "DONE":
            break
    w.kill()
    return gate, phases


def test_full_lifecycle_advances_only_on_verified_packets(tmp_path: Path) -> None:
    gate, phases = run_to_done(tmp_path / "a.db", kill_at=set())
    assert phases[-1] == "4:DONE"
    assert len(gate.executed) == 4 and len(gate.calls) == 4
    store = GroundStore(db_path=str(tmp_path / "a.db"))
    roles = [(v["step_index"], v["role"], v["kind"]) for v in MissionEngine(store).verifications("m1")]
    assert roles == [
        (0, "receipt", "action_receipt"),
        (1, "receipt", "action_receipt"),
        (2, "evidence", "flight_playback"),
        (2, "receipt", "action_receipt"),
        (3, "evidence", "event"),
        (4, "receipt", "action_receipt"),
    ]
    store.close()


@pytest.mark.parametrize("kill_at", [{k} for k in range(0, 24)] + [{3, 9, 15, 21}, set(range(0, 30, 2))])
def test_kill_at_any_point_resumes_with_no_duplicate_orders(tmp_path: Path, kill_at: set[int]) -> None:
    gate, phases = run_to_done(tmp_path / "k.db", kill_at=kill_at)
    assert phases[-1] == "4:DONE", phases
    # Exactly one accepted order per action step, whatever the kills did.
    assert sorted(a[0]["kind"] for a in gate.executed.values()) == sorted(RECEIPTS)
    assert len(gate.executed) == 4
    # A mission never goes backwards across a restart.
    steps = [int(p.split(":")[0]) for p in phases]
    assert steps == sorted(steps)


def test_lost_response_then_kill_resends_same_key_not_a_new_order(tmp_path: Path) -> None:
    gate = FakeGate()
    gate.lose_response_once = True  # order accepted, ack lost -> directive stays PENDING in the DB
    gate2, phases = run_to_done(tmp_path / "l.db", kill_at={1, 2}, gate=gate)
    assert phases[-1] == "4:DONE"
    assert len(gate.executed) == 4
    assert len(gate.calls) == 5 and len(set(gate.calls)) == 4  # one retry, same key, server dedup


def test_restart_log_shows_resume_point(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    gate = FakeGate()
    seqs = {"seq": 0, "tick": 0}
    w = World(tmp_path / "r.db", gate, seqs)
    w.engine.create_mission("m1", SPEC)
    for _ in range(5):
        w.tick()
    before = w.engine.get_mission("m1")
    assert before is not None and before["step_index"] >= 1
    w.kill()
    capsys.readouterr()
    w2 = World(tmp_path / "r.db", gate, seqs)
    w2.engine.resume()
    out = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    resumed = [r for r in out if r["event"] == "mission_resumed"]
    assert len(resumed) == 1
    r = resumed[0]
    assert r["mission_id"] == "m1" and r["step_index"] == before["step_index"]
    assert f"phase={before['phase']}" in r["detail"] and "last_verified=step" in r["detail"]
    w2.kill()


def _tiny(name: str = "fueling", **extra: Any) -> dict[str, Any]:
    return {"steps": [{"name": name, "actions": [{"kind": "fuel_assembly", "assembly_id": "asm1"}], **extra}]}


def _drive(w: World, receipt: dict[str, Any] | None, n: int = 3) -> None:
    for i in range(n):
        if receipt is not None and i == 1:
            w.packet("action_receipt", receipt)
        w.packet("event", {"category": "noise"})
        asyncio.run(w.loop.step_once())


def test_failed_receipt_retries_with_new_key_then_blocks(tmp_path: Path) -> None:
    gate, seqs = FakeGate(), {"seq": 0, "tick": 0}
    w = World(tmp_path / "f.db", gate, seqs)
    w.engine.create_mission("m1", _tiny(max_attempts=2))
    _drive(w, {"ok": False, "summary": "Fuel rejected for asm1"})
    m = w.engine.get_mission("m1")
    assert m is not None and m["attempt"] == 1 and m["status"] == "RUNNING"
    _drive(w, {"ok": False, "summary": "Fuel rejected for asm1"}, n=4)
    m = w.engine.get_mission("m1")
    assert m is not None and m["status"] == "BLOCKED" and "receipt_failed" in m["last_error"]
    assert len(gate.executed) == 2 and len(set(gate.calls)) == 2  # attempt 0 and attempt 1 keys
    w.kill()


def test_receipt_timeout_blocks_and_never_resends(tmp_path: Path) -> None:
    gate, seqs = FakeGate(), {"seq": 0, "tick": 0}
    w = World(tmp_path / "t.db", gate, seqs)
    w.engine.create_mission("m1", _tiny(receipt_timeout_ticks=3, max_attempts=5))
    _drive(w, None, n=12)
    m = w.engine.get_mission("m1")
    assert m is not None and m["status"] == "BLOCKED" and "receipt_timeout" in m["last_error"]
    assert len(gate.calls) == 1  # ambiguous outcome: no automatic second order
    w.engine.unblock("m1")
    m = w.engine.get_mission("m1")
    assert m is not None and m["status"] == "RUNNING"
    w.kill()


def test_one_receipt_verifies_only_one_mission(tmp_path: Path) -> None:
    gate, seqs = FakeGate(), {"seq": 0, "tick": 0}
    w = World(tmp_path / "c.db", gate, seqs)
    w.engine.create_mission("a", _tiny())
    w.engine.create_mission("b", _tiny())
    _drive(w, {"ok": True, "summary": "Fueled asm1", "created_id": ""}, n=4)
    done = [m["mission_id"] for m in w.engine.list_missions("DONE")]
    assert len(done) == 1  # the other keeps waiting for its own receipt
    w.kill()


def test_unmatched_receipt_does_not_advance(tmp_path: Path) -> None:
    gate, seqs = FakeGate(), {"seq": 0, "tick": 0}
    w = World(tmp_path / "u.db", gate, seqs)
    w.engine.create_mission("m1", _tiny())
    _drive(w, {"ok": True, "summary": "Built pad at earth_kourou", "created_id": "pad-1"}, n=4)
    m = w.engine.get_mission("m1")
    assert m is not None and m["status"] == "RUNNING" and m["step_index"] == 0
    w.kill()


def test_evidence_that_matches_but_failed_blocks(tmp_path: Path) -> None:
    gate, seqs = FakeGate(), {"seq": 0, "tick": 0}
    w = World(tmp_path / "e.db", gate, seqs)
    spec = _tiny(evidence={"kind": "flight_playback", "match": {"assembly_id": "asm1"}, "success": {"outcome": "success"}})
    w.engine.create_mission("m1", spec)
    _drive(w, {"ok": True, "summary": "Fueled asm1"}, n=2)
    w.packet("flight_playback", {"id": "f", "assembly_id": "asm1", "outcome": "crash"})
    _drive(w, None, n=2)
    m = w.engine.get_mission("m1")
    assert m is not None and m["status"] == "BLOCKED" and "evidence_failed" in m["last_error"]
    w.kill()


def test_spec_validation_rejects_unverifiable_steps() -> None:
    assert validate_spec(SPEC) == []
    assert validate_spec({"steps": []})
    assert validate_spec({"steps": [{"name": "x"}]})  # no actions, no evidence
    assert validate_spec({"steps": [{"name": "x", "evidence": {"kind": "event", "match": {}}}]})  # empty match
    assert validate_spec({"steps": [{"name": "x", "evidence": {"kind": "dm_received", "match": {"a": 1}}}]})
    assert validate_spec({"steps": [{"name": "x", "actions": [{}]}]})


def test_mission_api_roundtrip(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SWARM_WRITE_KEY","test-write")
    from fastapi.testclient import TestClient

    from ground_segment.api import create_app
    from ground_segment.control_loop import ControlLoopRuntimeState
    from ground_segment.ingestor import IngestorRuntimeState

    store = GroundStore(db_path=str(tmp_path / "api.db"))
    c = TestClient(create_app(SETTINGS, store, IngestorRuntimeState(), ControlLoopRuntimeState()))
    assert c.post("/missions", json={"mission_id": "bad", "spec": {"steps": []}}).status_code == 422
    assert c.post("/missions",json={"mission_id":"m1","spec":SPEC}).status_code==403
    c.headers.update({"X-Swarm-Write-Key":"test-write","X-Approver":"test"})
    assert c.post("/missions", json={"mission_id": "m1", "spec": SPEC}).json()["mission"]["status"] == "RUNNING"
    assert c.post("/missions", json={"mission_id": "m1", "spec": SPEC}).status_code == 200  # idempotent
    assert c.get("/missions").json()["count"] == 1
    assert c.get("/missions/m1").json()["verifications"] == []
    assert c.get("/missions/nope").status_code == 404
    store.close()


def test_only_the_gate_posts_actions() -> None:
    root = Path(__file__).resolve().parent.parent / "ground_segment"
    offenders = [
        p.name
        for p in root.glob("*.py")
        if p.name not in ("gate.py", "client.py") and ("submit_actions(" in p.read_text() or "/v1/company/actions" in p.read_text())
    ]
    assert offenders == []  # #6's single-writer gate wraps ActionGate; nothing may bypass it
