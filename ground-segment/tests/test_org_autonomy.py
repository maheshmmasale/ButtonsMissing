import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ground_segment.db import GroundStore
from ground_segment.org import autonomy, portal


@pytest.fixture
def kv(tmp_path):
    return GroundStore(db_path=str(tmp_path / "a.db"))


def test_defaults(kv):
    s = autonomy.state(kv)
    assert s["enabled"] is False and s["spent_usd"] == 0 and s["halted"] == "" and s["log"] == []
    assert s["budget_usd"] == autonomy.DEFAULT_BUDGET_USD


def test_enable_disable_and_halt_cleared(kv):
    assert autonomy.set_enabled(kv, True, "ann")["enabled"] is True
    assert autonomy.state(kv)["by"] == "ann"
    autonomy.halt(kv, "rud")
    assert autonomy.state(kv)["halted"] == "rud"
    assert autonomy.can_spend(kv, 1, 9e9) == (False, "halted: rud")
    autonomy.set_enabled(kv, False, "ann")
    assert autonomy.state(kv)["halted"] == "rud"
    autonomy.set_enabled(kv, True, "bob")
    assert autonomy.state(kv)["halted"] == ""


def test_can_spend_rules(kv):
    assert autonomy.can_spend(kv, 1, 9e9) == (False, "autonomy is off")
    autonomy.set_enabled(kv, True, "x")
    autonomy.set_budget(kv, 800_000, "x")
    assert autonomy.can_spend(kv, 0, 2_500_000)[0] is True
    assert autonomy.can_spend(kv, float("nan"), 9e9) == (False, "bad cost")
    assert autonomy.can_spend(kv, -1, 9e9) == (False, "bad cost")
    assert autonomy.can_spend(kv, 1, None) == (False, "cash unknown")
    ok, why = autonomy.can_spend(kv, 300_000, 1_200_000)
    assert not ok and "reserve" in why
    assert autonomy.can_spend(kv, 400_000, 2_500_000) == (True, "ok")
    autonomy.record_spend(kv, 400_000, "launch")
    assert autonomy.can_spend(kv, 400_000, 2_500_000)[0] is True
    autonomy.record_spend(kv, 400_000, "launch")
    ok, why = autonomy.can_spend(kv, 400_000, 2_500_000)
    assert not ok and "budget" in why and "$800,000 of $800,000" in why
    assert len(autonomy.state(kv)["log"]) == 2


def test_log_bounded(kv):
    for i in range(30):
        autonomy.record_spend(kv, 1, f"s{i}")
    assert len(autonomy.state(kv)["log"]) == 20


def test_set_budget_validation(kv):
    for bad in (-1, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            autonomy.set_budget(kv, bad, "x")
    autonomy.record_spend(kv, 500, "a")
    with pytest.raises(ValueError):
        autonomy.set_budget(kv, 400, "x")
    assert autonomy.set_budget(kv, 500, "x")["budget_usd"] == 500


def test_routes(kv):
    app = FastAPI()
    autonomy.routes(app, kv, key="k")
    c = TestClient(app)
    assert c.post("/autonomy", json={"enabled": True, "by": "a"}).status_code == 403
    assert c.post("/autonomy", json={"enabled": True}, headers={"X-Board-Key": "no"}).status_code == 403
    assert c.post("/autonomy/budget", json={"budget_usd": 5}).status_code == 403
    assert autonomy.state(kv)["enabled"] is False
    assert c.post("/autonomy", json={"enabled": True, "by": "a"}, headers={"X-Board-Key": "k"}).status_code == 200
    r = c.get("/autonomy").json()
    assert r["enabled"] is True and "log" not in r
    assert c.post("/autonomy/budget", json={"budget_usd": 5, "by": "a"}, headers={"X-Board-Key": "k"}).json()["budget_usd"] == 5
    assert c.post("/autonomy/budget", json={"budget_usd": -5}, headers={"X-Board-Key": "k"}).status_code == 400


def test_routes_unset_key_is_403(kv, monkeypatch):
    monkeypatch.delenv("ORG_BOARD_KEY", raising=False)
    app = FastAPI()
    autonomy.routes(app, kv)
    assert TestClient(app).post("/autonomy", json={"enabled": True}, headers={"X-Board-Key": ""}).status_code == 403


def _html(au, form=True):
    return portal.render_html({"loop": {"autonomy": au, "guidance_form": form}})


def test_render(kv):
    base = {"budget_usd": 800000.0, "spent_usd": 400000.0, "by": "ann", "at": "2026-12-12T10:00:00"}
    on = _html({**base, "enabled": True, "halted": ""})
    assert "AUTONOMOUS SHIPPING: ON" in on and "budget $400,000 of $800,000 used" in on and "Turn ON" in on and "Turn OFF" in on
    assert "AUTONOMOUS SHIPPING: OFF" in _html({**base, "enabled": False, "halted": ""})
    assert "Turn ON" not in _html({**base, "enabled": False, "halted": ""}, form=False)
    h = _html({**base, "enabled": True, "halted": "<script>alert(1)</script>"})
    assert "HALTED: &lt;script&gt;alert(1)&lt;/script&gt;" in h and "<script>alert(1)</script>" not in h
    assert "autonomy-panel" not in portal.render_html({"loop": {}})


def test_launch_incentive_defaults_to_zero_and_needs_the_board_key(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from ground_segment.db import GroundStore
    from ground_segment.org import autonomy

    kv = GroundStore(db_path=str(tmp_path / "i.db"))
    assert autonomy.state(kv)["launch_incentive_usd"] == 0.0
    app = FastAPI()
    autonomy.routes(app, kv, key="k1")
    c = TestClient(app)
    assert c.post("/autonomy/incentive", json={"usd": 600000, "by": "owner"}, headers={"X-Board-Key": "no"}).status_code == 403
    assert c.post("/autonomy/incentive", json={"usd": -5, "by": "owner"}, headers={"X-Board-Key": "k1"}).status_code == 400
    r = c.post("/autonomy/incentive", json={"usd": 600000, "by": "owner"}, headers={"X-Board-Key": "k1"})
    assert r.status_code == 200 and r.json()["launch_incentive_usd"] == 600000
    s = autonomy.state(kv)
    assert s["launch_incentive_usd"] == 600000 and s["incentive_by"] == "owner" and s["enabled"] is False   # the switch is separate
