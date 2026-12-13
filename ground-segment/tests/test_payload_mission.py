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
    MissionRefused,
    PowerKit,
    main,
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


ORDER = ["kit_blueprint", "kit_build", "upload_ascent", "bind_ascent", "upload_payload_fdir", "launch",
         "kit_deploy", "bind_payload_fdir", "payload_policy"]
LAUNCH = ORDER.index("launch")


def _approve_through(w, last: int) -> None:
    for i in range(last + 1):
        w.tick()
        w.engine.approve_step("p1", i, "dan")
        w.tick(3)


def _spec(**kw):
    return payload_mission(assembly_id=ASM, ascent_source=ASCENT, payload_fdir_source=PAYLOAD_FDIR, **kw)


class Sim:
    """Fake server behind the ActionGate: executes on the next tick and emits live-format receipts."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[dict[str, Any]]]] = []
        self.pending: list[list[dict[str, Any]]] = []
        self.deploy_created = "asm-999"
        self.build_receipt: dict[str, Any] | None = None   # replace kit_build's receipt (e.g. the live seq 4362 refusal)
        self.deploy_ok = True
        self.flight_assembly = None   # override to emit someone else's flight_playback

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
        self.extra_assemblies: list[dict[str, Any]] = []
        # steps 1-6 already done live (launch1-prep, receipts 2833-2843)
        self.packet("action_receipt", {"ok": True, "summary": "compiled & uploaded Edge Site Autonomy 'bm-fdir-ad14d67d30fd' (edge-38545)", "created_id": "edge-38545"})
        self.packet("action_receipt", {"ok": True, "summary": f"bound Edge Site Autonomy 'bm-fdir-ad14d67d30fd' (edge-38545) to {ASM} (0-lag local control active)"})
        self.pulse()

    def packet(self, kind: str, data: dict[str, Any]) -> None:
        self.seq += 1
        self.store.persist_packet(1, {"seq": self.seq, "tick": self.tick_n, "kind": kind, "data": data})

    def pulse(self) -> None:
        data = {"tick": self.tick_n, "cash": 3_000_000.0, "home_weather": self.weather,
                "assemblies": [{"assembly_id": ASM, "node_id": "earth_pacific_sea_alpha", "fuel_t": self.fuel, "health": 1.0}]
                + self.extra_assemblies}
        self.packet("telemetry_pulse", data)
        self.store.set_cache("latest_telemetry", data)

    def execute(self) -> None:
        for actions in self.sim.pending:
            a = actions[0]
            k, created = a["kind"], None
            if k == "register_blueprint":
                s, created = f"registered blueprint '{a['name']}' (bp-777)", "bp-777"
            elif k == "build_assembly" and self.sim.build_receipt is not None:
                self.packet("action_receipt", dict(self.sim.build_receipt))
                continue
            elif k == "build_assembly":
                s, created = f"built packed kit '{a['label']}' (kit-888), insured", "kit-888"
            elif k == "upload_flight_software":
                s, created = f"compiled & uploaded Ascent flight software '{a['name']}' (gnc-1)", "gnc-1"
            elif k == "bind_flight_software":
                s = f"bound Ascent GNC '{a['program_id']}' (gnc-1) to {a['assembly_id']}"
            elif k == "launch_transit":
                s, created = "ORBIT ACHIEVED (flt-2): Orbit achieved at T+520s: 264.9 x 304.3 km", "trn-2"
            elif k == "deploy_kit":
                if not self.sim.deploy_ok:
                    self.packet("action_receipt", {"ok": False, "summary": f"deploy_kit '{a['kit_id']}' refused: kit not at node"})
                    continue
                s, created = f"deployed kit kit-900 as '{a['label']}' ({self.sim.deploy_created}) at leo_equatorial", self.sim.deploy_created
            elif k == "upload_site_autonomy":
                s, created = f"compiled & uploaded Edge Site Autonomy '{a['name']}' (edge-2)", "edge-2"
            elif k == "bind_site_autonomy":
                s = f"bound Edge Site Autonomy '{a['program_id']}' (edge-2) to {a['assembly_id']} (0-lag local control active)"
            elif k == "set_policy":
                s = f"policy updated on {a['assembly_id']}: enabled, duty 1.00"
            self.packet("action_receipt", {"ok": True, "summary": s, "created_id": created})
            if k == "launch_transit":
                self.packet("flight_playback", {"id": "flt-2", "assembly_id": self.sim.flight_assembly or a["assembly_id"], "phase": "ascent",
                                                "outcome": "success", "achieved_periapsis_m": 264_900.0})
        self.sim.pending.clear()

    def tick(self, n: int = 1, pulse: bool = True) -> None:
        for _ in range(n):
            self.tick_n += 1
            self.execute()
            if pulse:
                self.pulse()
            asyncio.run(self.loop.step_once())

    def go_stale(self) -> None:
        """Ingestor died: no new pulses, last ones are minutes old, cache still says clear."""
        self.store._execute("UPDATE stream_packets SET received_at = '2026-12-12T00:00:00+00:00' WHERE kind = 'telemetry_pulse'")

    def mission(self, mid: str = "p1") -> dict[str, Any]:
        return self.engine.get_mission(mid)  # type: ignore[return-value]


def test_spec_starts_at_kit_blueprint_with_approvals_and_stricter_weather():
    spec = _spec()
    assert [s["name"] for s in spec["steps"]] == ORDER
    assert all(s["approval"] is True for s in spec["steps"]) and check_payload_spec(spec) == []
    launch = spec["steps"][LAUNCH]
    assert launch["require_weather"] == "clear;max_shear_ms=30;max_lightning=0.1"  # Ryan's 0.10, not Dan's 0.15
    assert launch["actions"][0]["kits"] == ["bm-power-kit-3"] and launch["actions"][0]["weather_override"] is False
    assert spec["ascent_sha12"] == "422c9f3efeac" and spec["payload_fdir_sha12"] == "2fcedd98933f"
    assert spec["steps"][LAUNCH]["preapprove"] == ["kit_deploy", "bind_payload_fdir"]
    assert spec["steps"][LAUNCH]["evidence"]["match"]["assembly_id"] == ASM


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
    for i, name in enumerate(ORDER):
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
    assert [k["kind"] for _, (k, *_) in w.sim.calls][LAUNCH] == "launch_transit"
    assert [k["kind"] for _, (k, *_) in w.sim.calls][LAUNCH - 1] == "upload_site_autonomy"  # payload FDIR uploaded pre-launch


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
    for i in range(LAUNCH + 2):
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
    _approve_through(w, LAUNCH - 1)
    w.weather = wx
    w.tick()
    w.engine.approve_step("p1", LAUNCH, "dan")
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
    for i in range(LAUNCH + 1):
        w.tick()
        w.engine.approve_step("p1", i, "dan")
        w.tick(3)
    assert not any(a[0]["kind"] == "launch_transit" for _, a in w.sim.calls)   # held at launch
    w.store.set_cache("manual_approval:p1", {"actor": "dan", "steps": _spec()["steps"],
                                             "epoch": w.store.get_cursor()["stream_epoch"]})
    w.tick(2)
    assert any(a[0]["kind"] == "launch_transit" for _, a in w.sim.calls)



def test_stale_telemetry_holds_the_launch_even_if_the_cache_says_clear(tmp_path):
    w = World(tmp_path)
    w.engine.create_mission("p1", _spec())
    _approve_through(w, LAUNCH - 1)
    w.tick()
    w.engine.approve_step("p1", LAUNCH, "dan")
    w.go_stale()
    w.tick(3, pulse=False)
    assert w.store.get_cache("latest_telemetry")["data"]["home_weather"]["clearance"] == "clear"
    assert not any(a[0]["kind"] == "launch_transit" for _, a in w.sim.calls)
    w.tick(2)   # telemetry back: launches
    assert any(a[0]["kind"] == "launch_transit" for _, a in w.sim.calls)


def test_launch_rechecks_preconditions_at_dispatch(tmp_path):
    w = World(tmp_path)
    w.engine.create_mission("p1", _spec())
    _approve_through(w, LAUNCH - 1)
    w.fuel = 300.0           # e.g. a leak / wrong vehicle after creation
    w.tick()
    w.engine.approve_step("p1", LAUNCH, "dan")
    w.tick(3)
    assert not any(a[0]["kind"] == "launch_transit" for _, a in w.sim.calls)


def test_someone_elses_flight_does_not_complete_our_launch(tmp_path):
    w = World(tmp_path)
    w.sim.flight_assembly = "asm-other"
    w.engine.create_mission("p1", _spec())
    _approve_through(w, LAUNCH)
    m = w.mission()
    assert m["step_index"] == LAUNCH and m["phase"] == "AWAIT_EVIDENCE"
    spec = json.loads(json.dumps(_spec()))
    spec["steps"][LAUNCH]["evidence"]["match"]["assembly_id"] = "asm-other"
    assert any("flight_playback of asm-38246" in p for p in check_payload_spec(spec))


def test_chain_preapproval_lets_deploy_and_bind_follow_without_delay(tmp_path):
    w = World(tmp_path)
    w.engine.create_mission("p1", _spec())
    _approve_through(w, LAUNCH - 1)
    w.tick()
    appr = w.engine.approve_step("p1", LAUNCH, "dan", chain=True)
    assert appr["preapproved"] == ["kit_deploy", "bind_payload_fdir"]
    w.tick(8)
    kinds = [a[0]["kind"] for _, a in w.sim.calls]
    assert kinds[-3:] == ["launch_transit", "deploy_kit", "bind_site_autonomy"]
    m = w.mission()
    assert m["step_index"] == ORDER.index("payload_policy") and m["phase"] == "ENQUEUE"   # policy still needs its own


def test_deploy_failure_blocks_with_the_unloading_hint(tmp_path):
    w = World(tmp_path)
    w.sim.deploy_ok = False
    w.engine.create_mission("p1", _spec())
    _approve_through(w, LAUNCH)
    w.tick()
    w.engine.approve_step("p1", LAUNCH + 1, "dan")
    w.tick(3)
    m = w.mission()
    assert m["status"] == "BLOCKED" and "unloading to node inventory" in m["last_error"]
    assert not any(a[0]["kind"] == "bind_site_autonomy" for _, a in w.sim.calls)


def test_audit_failure_refuses_the_approval(tmp_path, monkeypatch):
    from ground_segment import audit

    w = World(tmp_path)
    w.engine.create_mission("p1", _spec())
    w.tick()
    monkeypatch.setattr(audit.AuditLog, "append", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full")))
    with pytest.raises(ValueError, match="audit write failed"):
        w.engine.approve_step("p1", 0, "dan")
    assert w.store.get_cache("step_approval:p1:0:0") is None
    w.tick(3)
    assert w.sim.calls == []


def test_api_refuses_a_second_active_payload_mission(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_WRITE_KEY", "wk")
    w = World(tmp_path)
    c = TestClient(create_app(SETTINGS, w.store, IngestorRuntimeState(), ControlLoopRuntimeState()))
    hdr = {"X-Internal-Key": "ik", "X-Swarm-Write-Key": "wk", "X-Approver": "dan"}
    assert c.post("/missions", json={"mission_id": "p1", "spec": _spec()}, headers=hdr).status_code == 200
    r = c.post("/missions", json={"mission_id": "p2", "spec": _spec()}, headers=hdr)
    assert r.status_code == 409 and "already active" in r.text
    assert c.post("/missions", json={"mission_id": "p1", "spec": _spec()}, headers=hdr).status_code == 200  # same id: idempotent


def test_template_review_accepts_the_reordered_spec(tmp_path):
    from ground_segment.payload_review import review

    w = World(tmp_path)
    assert review(w.store, _spec()) == []
    moved = json.loads(json.dumps(_spec()))
    moved["steps"].insert(LAUNCH + 1, moved["steps"].pop(ORDER.index("upload_payload_fdir")))   # upload after launch
    assert review(w.store, moved) != []


def test_shipyard_rejection_blocks_without_retry(tmp_path):
    w = World(tmp_path)
    w.engine.create_mission("p1", _spec())
    _approve_through(w, 0)
    w.engine.approve_step("p1", 1, "dan")
    w.tick()
    w.sim.pending.clear()
    for name in ("other", PowerKit.blueprint_name):
        w.packet("action_receipt", {"ok": False, "summary": f"blueprint '{name}' requires Vacuum Orbital Shipyard assembly"})
        w.tick()
        if name == "other":
            assert w.mission()["status"] == "RUNNING"
    w.tick(18)
    assert w.mission()["status"] == "BLOCKED"
    assert "Vacuum Orbital Shipyard" in w.mission()["last_error"]
    assert len(w.sim.calls) == 2



def _to_deploy_with_chain(w):
    w.engine.create_mission("p1", _spec())
    _approve_through(w, LAUNCH - 1)
    w.tick()
    w.engine.approve_step("p1", LAUNCH, "dan", chain=True)


@pytest.mark.parametrize("created,why", [
    (ASM, "the launcher itself"),            # reviewer's probe: payload FDIR must never be bound to the launcher
    ("asm-old", "already existed"),          # an assembly seen in telemetry before the deploy step
])
def test_capture_must_be_a_new_assembly_or_nothing_is_bound(tmp_path, created, why):
    w = World(tmp_path)
    w.extra_assemblies = [{"assembly_id": "asm-old", "node_id": "leo_equatorial", "health": 1.0}]
    w.sim.deploy_created = created
    _to_deploy_with_chain(w)
    w.tick(8)
    m = w.mission()
    assert m["status"] == "BLOCKED" and "capture_rejected" in m["last_error"] and why in m["last_error"]
    assert not any(a[0]["kind"] == "bind_site_autonomy" for _, a in w.sim.calls)
    assert "DEPLOYED" not in w.engine.variables("p1")
    rec = w.store.get_cache(f"step_approval:p1:{ORDER.index('bind_payload_fdir')}:0")["data"]
    assert rec.get("voided")


def test_confirming_a_rejected_capture_still_needs_an_explicit_bind_approval(tmp_path):
    w = World(tmp_path)
    w.extra_assemblies = [{"assembly_id": "asm-old", "node_id": "leo_equatorial", "health": 1.0}]
    w.sim.deploy_created = "asm-old"
    _to_deploy_with_chain(w)
    w.tick(8)
    with pytest.raises(ValueError, match="exactly"):
        w.engine.confirm_capture("p1", "DEPLOYED", "asm-other", "dan")
    w.engine.confirm_capture("p1", "DEPLOYED", "asm-old", "dan")
    w.tick(3)
    m = w.mission()
    assert m["step_index"] == ORDER.index("bind_payload_fdir") and m["phase"] == "ENQUEUE"   # waits: pre-approval voided
    assert not any(a[0]["kind"] == "bind_site_autonomy" for _, a in w.sim.calls)
    appr = w.engine.approve_step("p1", ORDER.index("bind_payload_fdir"), "dan")
    assert appr["actions"][0]["assembly_id"] == "asm-old"   # the human saw the resolved id
    w.tick(3)
    assert any(a[0]["kind"] == "bind_site_autonomy" and a[0]["assembly_id"] == "asm-old" for _, a in w.sim.calls)


def test_the_launcher_can_never_be_confirmed_as_the_payload(tmp_path):
    w = World(tmp_path)
    w.sim.deploy_created = ASM
    _to_deploy_with_chain(w)
    w.tick(8)
    with pytest.raises(ValueError, match="launcher can never"):
        w.engine.confirm_capture("p1", "DEPLOYED", ASM, "dan")


def test_restart_voids_preapprovals(tmp_path):
    w = World(tmp_path)
    w.engine.create_mission("p1", _spec())
    _approve_through(w, LAUNCH - 1)
    w.weather = {**CLEAR, "clearance": "scrub"}   # hold the launch so the restart happens before deploy
    w.tick()
    w.engine.approve_step("p1", LAUNCH, "dan", chain=True)
    w.tick(2)
    w.engine.resume()                           # process restart
    w.weather = CLEAR
    w.tick(8)
    m = w.mission()
    assert m["step_index"] == ORDER.index("kit_deploy") and m["phase"] == "ENQUEUE"
    assert not any(a[0]["kind"] == "deploy_kit" for _, a in w.sim.calls)


def test_chain_preapproval_is_only_for_the_payload_launch(tmp_path):
    w = World(tmp_path)
    w.engine.create_mission("p1", _spec())
    w.tick()
    with pytest.raises(ValueError, match="only for an orbit-payload launch"):
        w.engine.approve_step("p1", 0, "dan", chain=True)
    other = json.loads(json.dumps(_spec()))
    other["name"] = "something-else"
    w.engine.create_mission("o1", other)
    w.store._execute("UPDATE missions SET step_index = ? WHERE mission_id = 'o1'", (LAUNCH,))
    with pytest.raises(ValueError, match="only for an orbit-payload launch"):
        w.engine.approve_step("o1", LAUNCH, "dan", chain=True)


def test_payload_locks_are_atomic_first_writer_wins(tmp_path):
    w = World(tmp_path)
    assert w.engine.claim_lock("payload_lock:asm:x", "m1") == "m1"
    assert w.engine.claim_lock("payload_lock:asm:x", "m2") == "m1"      # m1 holds while it is being created
    w.engine.create_mission("m1", _spec())
    assert w.engine.claim_lock("payload_lock:asm:x", "m2") == "m1"
    w.store._execute("UPDATE missions SET status = 'DONE' WHERE mission_id = 'm1'")
    assert w.engine.claim_lock("payload_lock:asm:x", "m2") == "m2"


def test_an_orphaned_lock_frees_after_a_minute(tmp_path):
    w = World(tmp_path)
    assert w.engine.claim_lock("payload_lock:kit:k", "ghost") == "ghost"   # mission never created
    w.store._execute("UPDATE kv_cache SET updated_at = '2026-12-12T00:00:00+00:00' WHERE cache_key = 'payload_lock:kit:k'")
    assert w.engine.claim_lock("payload_lock:kit:k", "m2") == "m2"

SEQ_4362 = json.loads((Path(__file__).parent / "data" / "receipt_seq4362_kit_build_refused.json").read_text())
# The real refusal named the v1 kit's blueprint; replay it against the kit the template builds now.
SEQ_4362 = {**SEQ_4362, "summary": SEQ_4362["summary"].replace("bm-power-leo-1", PowerKit.blueprint_name)}


def _dispatch_kit_build(w):
    w.engine.create_mission("p1", _spec())
    w.tick()
    w.engine.approve_step("p1", 0, "dan")
    w.tick(3)
    assert w.mission()["step_index"] == 1
    w.engine.approve_step("p1", 1, "dan")
    asyncio.run(w.loop.step_once())          # kit_build dispatched
    assert w.sim.calls[-1][1][0]["kind"] == "build_assembly"


def test_replayed_seq_4362_refusal_blocks_at_once_with_its_summary(tmp_path):
    """#121: the live kit_build refusal named the blueprint, not the kit label; it must block, not time out."""
    w = World(tmp_path)
    w.sim.build_receipt = SEQ_4362
    _dispatch_kit_build(w)
    w.tick()                                  # the refusal arrives and is processed in this tick
    m = w.mission()
    assert m["status"] == "BLOCKED", m
    assert m["last_error"].startswith(f"receipt_failed: blueprint '{PowerKit.blueprint_name}' requires Vacuum Orbital Shipyard")
    assert "outcome unknown" not in m["last_error"]


def test_a_refusal_that_does_not_name_the_step_is_ignored(tmp_path):
    w = World(tmp_path)
    w.sim.build_receipt = {**SEQ_4362, "summary": "blueprint 'someone-elses-bp' requires Vacuum Orbital Shipyard assembly"}
    _dispatch_kit_build(w)
    w.tick(4)
    m = w.mission()
    assert m["status"] == "RUNNING" and m["step_index"] == 1 and m["phase"] == "SENT"


def test_every_payload_step_has_refusal_identifiers_and_placeholders_resolve(tmp_path):
    spec = _spec()
    assert all(st["refusal_contains"] for st in spec["steps"])
    bad = json.loads(json.dumps(spec))
    bad["steps"][1]["refusal_contains"] = []
    assert any("refusal_contains" in p for p in check_payload_spec(bad))
    w = World(tmp_path)
    w.engine.create_mission("p1", spec)
    w.store.set_cache("mission_vars:p1", {"BP": "bp-777", "DEPLOYED": "asm-999"})
    step, missing = w.engine.resolve_step("p1", spec["steps"][-1])
    assert step["refusal_contains"] == ["asm-999"] and not missing


def test_power_kit_is_earth_buildable():
    """Receipt seq 4362: modules with an off-Earth BOM need an orbital shipyard, so kit_build is refused."""

    catalog = json.loads((REPO / "economy/tests/data/catalog.json").read_text())
    modules = {m["kind"]: m for m in catalog["modules"]}
    kit = PowerKit()
    parts = [modules[k] for k in (kit.frame, *kit.modules)]
    for field in ("fab_rare_t", "fab_semiconductors_t", "fab_pgms_t", "fab_thorium_t"):
        assert all(part[field] == 0 for part in parts)
    assert len(kit.modules) <= modules[kit.frame]["slot_capacity"]
    assert sum(p["mass_t"] for p in parts) <= kit.mass_t
    assert sum(p["power_gen_kw"] - p["power_draw_kw"] for p in parts) > 0
    assert sum(p["heat_reject_kw"] - p["heat_gen_kw"] for p in parts) > 0
    assert kit.label != "bm-power-kit-1" and kit.blueprint_name != "bm-power-leo-1"


def test_replacement_cli_id_includes_kit_label(capsys):
    flight = REPO / "astrokit/flight_sw"
    assert main(["--assembly", ASM, "--payload-kit", "power",
                 "--ascent", str(flight / "ascent_starter_11_6t.py"),
                 "--payload-fdir", str(flight / "site_payload_leo.py")]) == 0
    assert f"mission_id payload-{ASM}-{PowerKit.label}-" in capsys.readouterr().out


def test_preflight_and_create_detect_blocked_legacy_payload(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_WRITE_KEY", "wk")
    w = World(tmp_path)
    old = _spec()
    old["kit_label"] = "old-kit"
    w.engine.create_mission("old", old)
    w.store._execute("UPDATE missions SET status='BLOCKED'")
    c = TestClient(create_app(SETTINGS, w.store, IngestorRuntimeState(), ControlLoopRuntimeState()))
    header = {"X-Internal-Key": "ik", "X-Swarm-Write-Key": "wk", "X-Approver": "operator"}
    body = {"mission_id": "replacement", "spec": _spec()}
    check = c.post("/missions/preflight", json=body, headers=header).json()
    assert not check["checks_passed"] and any("Blocked payload mission old" in p for p in check["problems"])
    assert c.post("/missions", json=body, headers=header).status_code == 409
    assert not w.engine.get_mission("replacement")
    assert not w.store.get_cache(f"payload_lock:asm:{ASM}")
