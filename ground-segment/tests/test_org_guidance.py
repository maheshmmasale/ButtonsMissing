import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ground_segment.db import GroundStore
from ground_segment.org import guidance
from ground_segment.org.store import OrgStore


@pytest.fixture
def org(tmp_path):
    o = OrgStore(GroundStore(db_path=str(tmp_path / "g.db")))
    guidance.init(o)
    return o


def test_memo_reaches_only_its_recipient_and_ceo(org):
    g1 = guidance.post(org, "vp_launch", "Fly only with a revenue payload.", 100)
    guidance.post(org, "all", "Protect the reserve above all.", 101)
    assert len(guidance.active(org, 105, "ceo")) == 2
    assert [m["text"] for m in guidance.active(org, 105, "vp_markets")] == ["Protect the reserve above all."]
    assert len(guidance.active(org, 105, "vp_launch")) == 2
    assert guidance.for_context(org, 105, "vp_launch")[0].startswith("Protect")
    tasks = org.tasks(org="vp_launch")
    assert any(t["task_id"] == f"guidance:{g1}:vp_launch" for t in tasks) and len(tasks) == 2
    assert len(org.tasks(org="cfo")) == 1                      # the "all" memo only
    guidance.retire(org, g1)
    assert len(guidance.active(org, 105, "vp_launch")) == 1
    assert guidance.active(org, 5000, "ceo") == []             # expired


def test_validation(org):
    with pytest.raises(ValueError):
        guidance.post(org, "nobody", "x", 1)
    with pytest.raises(ValueError):
        guidance.post(org, "ceo", "   ", 1)


def test_routes_need_the_board_key(org):
    app = FastAPI()
    guidance.routes(app, org, lambda: 200, key="s3cret")
    c = TestClient(app)
    assert c.post("/guidance", json={"to": "ceo", "text": "hello"}).status_code == 403
    assert c.post("/guidance", json={"to": "ceo", "text": "hello"}, headers={"X-Board-Key": "wrong"}).status_code == 403
    r = c.post("/guidance", json={"to": "ceo", "text": "Focus on revenue."}, headers={"X-Board-Key": "s3cret"})
    assert r.status_code == 200 and guidance.active(org, 201, "ceo")[0]["text"] == "Focus on revenue."
    assert c.post("/guidance", json={"to": "zzz", "text": "x"}, headers={"X-Board-Key": "s3cret"}).status_code == 400
    disabled = FastAPI()
    guidance.routes(disabled, org, lambda: 200, key="")
    assert TestClient(disabled).post("/guidance", json={"to": "ceo", "text": "x"}, headers={"X-Board-Key": ""}).status_code == 403
