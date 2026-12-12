import asyncio
import json
from decimal import Decimal

import httpx
import pytest
from fastapi.testclient import TestClient

from ground_segment.audit import AuditLog
from ground_segment.budget import Budget
from ground_segment.db import GroundStore
from ground_segment.missions import MissionEngine
from ground_segment.orchestrator import Claude
from ground_segment.swarm_status import observer_app
from ground_segment.team import Question, ask

KEY = "team-test-" + "x" * 32


@pytest.fixture
def team(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARM_TEAM_KEY", KEY)
    monkeypatch.setenv("SWARM_WRITE_KEY", "operator")
    store = GroundStore(db_path=str(tmp_path / "team.db"))
    store.reset_epoch(1)
    MissionEngine(store)
    AuditLog(store)
    store.set_cache("swarm_runtime", {"mode": "shadow", "cap": 5})
    store.persist_packet(
        1,
        {
            "tick": 50,
            "seq": 1,
            "kind": "telemetry_pulse",
            "data": {"cash": 900, "private": "hidden", "assemblies": []},
        },
    )
    store.persist_packet(
        1,
        {
            "tick": 50,
            "seq": 2,
            "kind": "action_receipt",
            "data": {"ok": True, "summary": "accepted", "private": "hidden"},
        },
    )
    model = Claude(
        "unused", "test", Budget(store, (Decimal(1),) * 4, Decimal(0), Decimal(5))
    )
    with TestClient(observer_app(store, "read", model, lambda: True)) as c:
        yield store, model, c
    store.close()


def test_team_permissions(team, monkeypatch):
    db, _, c = team
    assert c.get("/chat").status_code == 200
    assert c.get("/chat.js").status_code == 200
    assert c.post("/chat", json={"question": "hi"}).status_code == 401
    for view in ("missions", "decisions", "market", "receipts", "telemetry"):
        url = "/team/" + view
        assert c.get(url).status_code == 401
        response = c.get(url, headers={"X-Team-Key": KEY})
        assert response.status_code == 200 and response.json()["tick"] == 50
        assert "hidden" not in response.text
    c.headers.update({"X-Team-Key": KEY})
    assert c.post("/swarm/stop").status_code == 403
    assert c.post("/swarm/approve/fake").status_code == 403
    assert c.post("/missions").status_code == 404
    assert c.get("/team/telemetry?limit=51").status_code == 422
    assert c.post("/chat", json={"question": " "}).status_code == 422
    assert c.post("/chat", json={"question": "X" * 2001}).status_code == 422
    assert c.post("/chat", json={"question": KEY}).status_code == 400
    db.set_cache("dispatch_stopped", True)
    assert c.post("/chat", json={"question": "hello"}).status_code == 503
    monkeypatch.delenv("SWARM_TEAM_KEY")
    assert c.get("/team/telemetry").status_code == 401


def test_chat_followup_and_budget(team):
    db, model, _ = team

    def reply(request):
        sent = json.loads(request.content)
        assert "tools" not in sent
        payload = json.loads(sent["messages"][0]["content"])
        assert payload["history"][0]["answer"] == "previous"
        assert payload["snapshot"]["telemetry"]["cash"] == 900
        assert "hidden" not in request.content.decode()
        if request.url.path.endswith("/count_tokens"):
            return httpx.Response(200, json={"input_tokens": 1200})
        return httpx.Response(
            200,
            json={
                "stop_reason": "end_turn",
                "content": [
                    {"type": "thinking", "thinking": "private"},
                    {"type": "text", "text": "Cash is 900."},
                ],
                "usage": {"input_tokens": 1200, "output_tokens": 10},
            },
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            q = Question(
                question="What about cash?",
                history=[{"question": "Last decision?", "answer": "previous"}],
            )
            result = await ask(model, q, client, lambda: True)
            assert result["answer"] == "Cash is 900."
            assert db.get_cache("chat_spend")["data"] == model.budget.spent() == 1210
            db.set_cache("chat_spend", 1000000)
            from fastapi import HTTPException

            with pytest.raises(HTTPException) as e:
                await ask(model, q, client, lambda: True)
            assert e.value.status_code == 429

    asyncio.run(run())
    assert not db.list_directives() and not MissionEngine(db).list_missions()


def test_latest_model_decision_survives_rule_waits(team):
    db, _, client = team
    log = AuditLog(db)
    for n in range(1, 10):
        log.append(
            "swarm",
            "decision",
            {
                "summary": {"tick": n, "epoch": 1},
                "decision": {"choice": "WAIT", "reason": "risk"},
                "result": "wait",
                "model_call": {"text": "private"} if n == 1 else None,
            },
        )
    r = client.get("/team/decisions?limit=1", headers={"X-Team-Key": KEY})
    assert (
        r.json()["last_claude"]["tick"] == 1 and r.json()["decisions"][0]["tick"] == 9
    )
    assert "private" not in r.text
