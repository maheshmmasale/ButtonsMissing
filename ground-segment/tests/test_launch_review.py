from types import SimpleNamespace

from fastapi.testclient import TestClient
from test_payload_mission import ASM, SETTINGS, World, _spec

from ground_segment.api import create_app
from ground_segment.control_loop import ControlLoopRuntimeState
from ground_segment.ingestor import IngestorRuntimeState
from ground_segment.payload_review import review


def test_review_is_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_WRITE_KEY", "wk")
    w = World(tmp_path)
    app = create_app(
        SETTINGS, w.store, IngestorRuntimeState(), ControlLoopRuntimeState()
    )
    app.state.writer = SimpleNamespace(status=lambda: {"holder": True})
    c = TestClient(app)

    def check():
        return c.post(
            "/missions/preflight",
            headers={"X-Internal-Key": "ik"},
            json={"mission_id": "review", "spec": _spec()},
        ).json()

    r = check()
    assert r["checks_passed"] and not r["submitted"] and not r["approved"], r
    w.store.set_cache("dispatch_stopped", True)
    assert not check()["checks_passed"]
    assert not w.engine.list_missions() and not any(
        w.store.get_directive_counts().values()
    )


def test_changed_binding_and_weakened_weather(tmp_path):
    w = World(tmp_path)
    spec = _spec()
    spec["steps"][4]["require_weather"] = "clear;max_lightning=1"
    assert review(w.store, spec)
    w.packet(
        "action_receipt",
        {
            "ok": True,
            "summary": f"bound Edge Site Autonomy 'other' (edge-1) to {ASM} (active)",
        },
    )
    assert review(w.store, _spec())
