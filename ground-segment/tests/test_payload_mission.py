"""Launch-2 payload mission (#107, option A): central writer, per-step human approval, receipt-driven."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ground_segment.api import create_app
from ground_segment.config import Settings
from ground_segment.control_loop import ControlLoop, ControlLoopRuntimeState
from ground_segment.db import GroundStore
from ground_segment.ingestor import IngestorRuntimeState
from ground_segment.missions import MissionEngine
from ground_segment.orbit_mission import (
    WEATHER_DAN,
    MissionRefused,
    check_payload_preconditions,
    check_payload_spec,
    payload_mission,
    sha12,
)

REPO = Path(__file__).resolve().parents[2]
ASCENT = (REPO / "astrokit/flight_sw/ascent_starter_11_6t.py").read_text()
PAYLOAD_FDIR = (REPO / "astrokit/flight_sw/site_payload_leo.py").read_text()
ASM = "asm-38246"
SETTINGS = Settings(spacerace_api_url="https://sim.example.com", spacerace_api_token="sr-test", spacerace_site_gate="",
                    database_url="", db_path="", host="127.0.0.1", port=8080, control_tick_seconds=0.0,
                    internal_api_key="ik", anthropic_api_key="", durable_api_key="")
CLEAR = {"spaceport_id": "earth_pacific_sea_alpha", "clearance": "clear", "wind_shear_ms": 7.0, "lightning_risk": 0.0}


def _spec(**kw):
    return payload_mission(assembly_id=ASM, ascent_source=ASCENT, payload_fdir_source=PAYLOAD_FDIR, **kw)


class Sim:
    """Fake server behind the ActionGate: executes on the next tick and emits live-format receipts."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[dict[str, Any]]]] = []
        self.pending: list[list[dict[str, Any]]] = []
        self.deploy_created = "asm-999"

    async def submit(self, idempotency_key: str, actions: list[dict[str, Any]]) -> dict[str, Any]:
        self.calls.append((idempotency_key, actions))
        self.pending.append(actions)
        return {"ok": True, "queued": 1, "deduplicated": False}


class World:
    def __init__(self, tmp: Path, weather: dict[str, Any] | None = None, fuel: float = 519.9) -> None:
        self.store = GroundStore(db_path=str(tmp / "ledger.db"))
        self.engine = MissionEngine(self.store)
        self.sim = Sim()
        self.loop = ControlLoop(SETTINGS, self.store, object(), gate=self.sim, missions=self.engine)  # type: ignore[arg-type]
        self.seq, self.tick_n = 3000, 3000
        self.weather = dict(weather or CLEAR)
        self.fuel = fuel
        # steps 1-6 already done live (launch1-prep, receipts 2833-2843)
        self.packet("action_receipt", {"ok": True, "summary": "compiled & uploaded Edge Site Autonomy 'bm-fdir-ad14d67d30fd' (edge-38545)", "created_id": "edge-38545"})
        self.packet("action_receipt", {"ok": True, "summary": f"bound Edge Site Autonomy 'bm-fdir-ad14d67d30fd' (edge-38545) to {ASM} (0-lag local control active)"})
        self.pulse()

    def packet(self, kind: str, data: dict[str, Any]) -> None:
        self.seq += 1
        self.store.persist_packet(1, {"seq": self.seq, "tick": self.tick_n, "kind": kind, "data": data})

    def pulse(self) -> None:
        data = {"tick": self.tick_n, "cash": 3_000_000.0, "home_weather": self.weather,
                "assemblies": [{"assembly_id": ASM, "node_id": "earth_pacific_sea_alpha", "fuel_t": self.fuel, "health": 1.0}]}
        self.packet("telemetry_pulse", data)
        self.store.set_cache("latest_telemetry", data)

    def execute(self) -> None:
        for actions in self.sim.pending:
            a = actions[0]
            k, created = a["kind"], None
            if k == "register_blueprint":
                s, created = f"registered blueprint '{a['name']}' (bp-777)", "bp-777"
            elif k == "build_assembly":
                s, created = f"built packed kit '{a['label']}' (kit-888), insured", "kit-888"
            elif k == "upload_flight_software":
                s, created = f"compiled & uploaded Ascent flight software '{a['name']}' (gnc-1)", "gnc-1"
            elif k == "bind_flight_software":
                s = f"bound Ascent GNC '{a['program_id']}' (gnc-1) to {a['assembly_id']}"
            elif k == "launch_transit":
                s, created = "ORBIT ACHIEVED (flt-2): Orbit achieved at T+520s: 264.9 x 304.3 km", "trn-2"
            elif k == "deploy_kit":
                s, created = f"deployed kit '{a['kit_id']}' as '{a['label']}' ({self.sim.deploy_created})", self.sim.deploy_created
            elif k == "upload_site_autonomy":
                s, created = f"compiled & uploaded Edge Site Autonomy '{a['name']}' (edge-2)", "edge-2"
            elif k == "bind_site_autonomy":
                s = f"bound Edge Site Autonomy '{a['program_id']}' (edge-2) to {a['assembly_id']} (0-lag local control active)"
            elif k == "set_policy":
                s = f"policy updated on {a['assembly_id']}: enabled, duty 1.00"
            self.packet("action_receipt", {"ok": True, "summary": s, "created_id": created})
            if k == "launch_transit":
                self.packet("flight_playback", {"id": "flt-2", "assembly_id": a["assembly_id"], "phase": "ascent",
                                                "outcome": "success", "achieved_periapsis_m": 264_900.0})
        self.sim.pending.clear()

    def tick(self, n: int = 1) -> None:
        for _ in range(n):
            self.tick_n += 1
            self.execute()
            self.pulse()
            asyncio.run(self.loop.step_once())

    def mission(self, mid: str = "p1") -> dict[str, Any]:
        return self.engine.get_mission(mid)  # type: ignore[return-value]


def test_spec_starts_at_kit_blueprint_with_approvals_and_stricter_weather():
    spec = _spec()
    assert [s["name"] for s in spec["steps"]] == ["kit_blueprint", "kit_build", "upload_ascent", "bind_ascent", "launch",
                                                   "kit_deploy", "upload_payload_fdir", "bind_payload_fdir", "payload_policy"]
    assert all(s["approval"] is True for s in spec["steps"]) and check_payload_spec(spec) == []
    launch = spec["steps"][4]
    assert launch["require_weather"] == "clear;max_shear_ms=30;max_lightning=0.1"  # Ryan's 0.10, not Dan's 0.15
    assert launch["actions"][0]["kits"] == ["bm-power-kit-1"] and launch["actions"][0]["weather_override"] is False
    assert spec["ascent_sha12"] == "422c9f3efeac" and spec["payload_fdir_sha12"] == "2fcedd98933f"
    assert _spec(weather=WEATHER_DAN)["steps"][4]["require_weather"].endswith("max_lightning=0.15")


def test_hash_and_shape_refusals():
    with pytest.raises(MissionRefused, match="not HITL-qualified for 11.6"):
        payload_mission(assembly_id=ASM, ascent_source=ASCENT + "# x\n", payload_fdir_source=PAYLOAD_FDIR)
    with pytest.raises(MissionRefused, match="payload FDIR"):
        payload_mission(assembly_id=ASM, ascent_source=ASCENT, payload_fdir_source=PAYLOAD_FDIR + "# x\n")

    def tampered(fn):
        spec = json.loads(json.dumps(_spec()))
        fn(spec)
        return check_payload_spec(spec)

    def step(spec, name):
        return next(s for s in spec["steps"] if s["name"] == name)

    assert any("ascent source" in p for p in tampered(lambda s: step(s, "upload_ascent")["actions"][0].update(source=ASCENT + "#")))
    assert any("payload FDIR" in p for p in tampered(lambda s: step(s, "upload_payload_fdir")["actions"][0].update(source="x")))
    assert any("approval" in p for p in tampered(lambda s: step(s, "kit_build").pop("approval")))
    assert any("weather_override" in p for p in tampered(lambda s: step(s, "launch")["actions"][0].update(weather_override=True)))
    assert any("weather-gated" in p for p in tampered(lambda s: step(s, "launch").pop("require_weather")))
    assert any("{DEPLOYED}" in p for p in tampered(lambda s: step(s, "payload_policy")["actions"][0].update(assembly_id="asm-x")))
    assert any("steps must be exactly" in p for p in tampered(lambda s: s["steps"].pop(5)))


def test_preconditions_need_the_live_fdir_bind_and_fuel(tmp_path):
    w = World(tmp_path)
    assert check_payload_preconditions(w.store, _spec()) == []
    (tmp_path / "b").mkdir()
    w2 = World(tmp_path / "b", fuel=10.0)
    assert any("fuel" in p for p in check_payload_preconditions(w2.store, _spec()))
    empty = GroundStore(db_path=str(tmp_path / "empty.db"))
    assert any("no ok receipt binding" in p for p in check_payload_preconditions(empty, _spec()))


def test_pauses_for_approval_at_every_step_and_advances_only_on_receipts(tmp_path):
    w = World(tmp_path)
    w.engine.create_mission("p1", _spec())
    for i, name in enumerate(["kit_blueprint", "kit_build", "upload_ascent", "bind_ascent", "launch",
                              "kit_deploy", "upload_payload_fdir", "bind_payload_fdir", "payload_policy"]):
        sent_before = len(w.sim.calls)
        w.tick(3)
        m = w.mission()
        assert m["step_index"] == i and m["phase"] == "ENQUEUE" and len(w.sim.calls) == sent_before, (name, m)
        appr = w.engine.approve_step("p1", i, "dan")
        assert appr["step"] == name
        asyncio.run(w.loop.step_once())        # directive enqueued and dispatched; no receipt yet
        assert len(w.sim.calls) == sent_before + 1
        assert w.mission()["step_index"] == i   # does not advance without the receipt
        w.tick(2)                                # receipt (and flight_playback for launch) arrives
    m = w.mission()
    assert m["status"] == "DONE", m
    sent = {a[0]["kind"]: a[0] for _, a in w.sim.calls}
    assert sent["build_assembly"]["blueprint_id"] == "bp-777"
    assert sent["bind_site_autonomy"]["assembly_id"] == "asm-999" and sent["set_policy"]["assembly_id"] == "asm-999"
    assert [k["kind"] for _, (k, *_) in w.sim.calls][4] == "launch_transit"


def test_approval_is_bound_to_the_exact_resolved_actions(tmp_path):
    w = World(tmp_path)
    w.engine.create_mission("p1", _spec())
    w.tick()
    with pytest.raises(ValueError, match="not the step awaiting approval"):
        w.engine.approve_step("p1", 1, "dan")          # kit_build before its turn
    w.engine.approve_step("p1", 0, "dan")
    w.tick(3)
    assert w.mission()["step_index"] == 1
    w.engine.approve_step("p1", 1, "dan")              # approves blueprint_id bp-777
    w.store.set_cache("mission_vars:p1", {"BP": "bp-evil"})  # ids change after approval
    w.tick(3)
    assert w.mission()["step_index"] == 1 and all(a[0]["kind"] != "build_assembly" for _, a in w.sim.calls)


def test_capture_failure_blocks_instead_of_guessing(tmp_path):
    w = World(tmp_path)
    w.sim.deploy_created = ""   # deploy receipt without the new assembly id
    w.engine.create_mission("p1", _spec())
    for i in range(6):
        w.tick()
        w.engine.approve_step("p1", i, "dan")
        w.tick(3)
    m = w.mission()
    assert m["status"] == "BLOCKED" and "capture_failed" in m["last_error"]


@pytest.mark.parametrize("wx,held", [
    ({**CLEAR, "lightning_risk": 0.12}, True),    # Dan's 0.15 would allow this; Ryan's 0.10 holds it
    ({**CLEAR, "wind_shear_ms": 31.0}, True),
    ({**CLEAR, "clearance": "caution"}, True),
    (CLEAR, False),
])
def test_launch_is_weather_gated(tmp_path, wx, held):
    w = World(tmp_path)
    w.engine.create_mission("p1", _spec())
    for i in range(4):
        w.tick()
        w.engine.approve_step("p1", i, "dan")
        w.tick(3)
    w.weather = wx
    w.tick()
    w.engine.approve_step("p1", 4, "dan")
    w.tick(3)
    launched = any(a[0]["kind"] == "launch_transit" for _, a in w.sim.calls)
    assert launched is (not held)


def test_api_creates_only_valid_seeded_payload_missions_and_approves_steps(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_WRITE_KEY", "wk")
    w = World(tmp_path)
    app = create_app(SETTINGS, w.store, IngestorRuntimeState(), ControlLoopRuntimeState())
    c = TestClient(app)
    hdr = {"X-Internal-Key": "ik", "X-Swarm-Write-Key": "wk", "X-Approver": "dan"}
    spec = _spec()
    bad = json.loads(json.dumps(spec))
    bad["steps"][2]["actions"][0]["source"] += "# tampered\n"
    assert c.post("/missions", json={"mission_id": "p1", "spec": bad}, headers=hdr).status_code == 422
    assert c.post("/missions", json={"mission_id": "p1", "spec": spec}, headers={"X-Internal-Key": "ik"}).status_code == 403
    r = c.post("/missions", json={"mission_id": "p1", "spec": spec}, headers=hdr)
    assert r.status_code == 200, r.text
    assert w.store.get_cache("manual_approval:p1")["data"]["actor"] == "dan"   # what the writer checks for launch
    w.tick()
    assert c.post("/missions/p1/steps/0/approve", headers={"X-Internal-Key": "ik", "X-Swarm-Write-Key": "wk"}).status_code == 403
    r = c.post("/missions/p1/steps/0/approve", headers=hdr)
    assert r.status_code == 200 and r.json()["approval"]["step"] == "kit_blueprint"
    assert c.post("/missions/p1/steps/3/approve", headers=hdr).status_code == 409
    empty = GroundStore(db_path=str(tmp_path / "e.db"))
    c2 = TestClient(create_app(SETTINGS, empty, IngestorRuntimeState(), ControlLoopRuntimeState()))
    r = c2.post("/missions", json={"mission_id": "p2", "spec": spec}, headers=hdr)
    assert r.status_code == 422 and "no ok receipt binding" in r.text


class ValidWriter:
    def valid(self):
        return True


def test_with_a_writer_the_launch_needs_the_named_creation_approval(tmp_path, monkeypatch):
    """#60's control loop holds a manual-mission launch unless POST /missions recorded a named approval."""
    w = World(tmp_path)
    w.loop.writer = ValidWriter()
    w.engine.create_mission("p1", _spec())        # created WITHOUT the API's named approval
    for i in range(5):
        w.tick()
        w.engine.approve_step("p1", i, "dan")
        w.tick(3)
    assert not any(a[0]["kind"] == "launch_transit" for _, a in w.sim.calls)   # held at launch
    w.store.set_cache("manual_approval:p1", {"actor": "dan", "steps": _spec()["steps"],
                                             "epoch": w.store.get_cursor()["stream_epoch"]})
    w.tick(2)
    assert any(a[0]["kind"] == "launch_transit" for _, a in w.sim.calls)
