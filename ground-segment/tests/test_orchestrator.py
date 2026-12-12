"""Synthetic ledger, provider and dispatch only. No live API calls."""

import asyncio
import json
import os
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest

from ground_segment.budget import Budget
from ground_segment.config import load_settings
from ground_segment.control_loop import ControlLoop
from ground_segment.db import GroundStore
from ground_segment.missions import MissionEngine
from ground_segment.orchestrator import (
    Claude,
    Decision,
    Orchestrator,
    Proposal,
    configured,
)


def packet(db, seq, kind="telemetry_pulse", **data):
    db.persist_packet(
        1, {"tick": seq, "seq": seq, "kind": kind, "data": dict(data, tick=seq)}
    )


@pytest.fixture
def world(tmp_path):
    db = GroundStore(db_path=str(tmp_path / "replay.db"))
    db.reset_epoch(1)
    packet(db, 1, cash=100)
    yield db
    db.close()


def candidate(**overrides):
    return Proposal.model_validate(
        dict(
            {
                "id": "p1",
                "epoch": 1,
                "trigger": "heartbeat",
                "expires_tick": 10,
                "max_cost_usd": 60,
                "revenue_usd": 90,
                "spec": {
                    "steps": [
                        {
                            "name": "fuel",
                            "require_weather": "clear",
                            "actions": [
                                {"kind": "fuel_assembly", "assembly_id": "asm1"}
                            ],
                        }
                    ]
                },
            },
            **overrides,
        )
    )


def worker(db, live=True, model=None, **kwargs):
    if model is None:
        model = AsyncMock()
        model.choose.return_value = Decision(choice="p1", reason="progress")
    return Orchestrator(MissionEngine(db), model, [candidate(**kwargs)], live)


def step(w, now=1):
    return asyncio.run(w.step(None, now))


def replay(db):
    db.reset_epoch(1)
    packet(db, 1, cash=100, home_weather={"clearance": "scrub"})
    w = worker(db)
    assert step(w)["result"] == "enqueued"
    gate = AsyncMock()
    gate.submit.return_value = {"queued": 1}
    loop = ControlLoop(load_settings(), db, None, gate=gate)
    loop.swarm_live = True
    assert asyncio.run(loop.step_once()) == 0
    packet(db, 2, cash=100, home_weather={"clearance": "clear"})
    db.set_cache("dispatch_stopped", True)
    assert asyncio.run(loop.step_once()) == 0
    assert step(worker(db), 62) is None
    db.set_cache("dispatch_stopped", False)
    assert asyncio.run(loop.step_once()) == 1
    assert asyncio.run(loop.step_once()) == 0
    assert gate.submit.await_count == 1
    assert step(worker(db), 62) is None
    packet(db, 3, "action_receipt", ok=True, summary="Fueled asm1")
    asyncio.run(loop.step_once())
    assert w.engine.get_mission(candidate().mid)["status"] == "DONE"
    assert step(w, 63)["summary"]["events"] == ["heartbeat", "milestone"]


def test_verified_cycle(world):
    replay(world)


@pytest.mark.skipif(
    not os.getenv("SWARM_TEST_PG_URL"), reason="Requires isolated empty PostgreSQL"
)
def test_postgres_cycle():
    db = GroundStore(database_url=os.environ["SWARM_TEST_PG_URL"])
    try:
        replay(db)
    finally:
        db.close()


def test_defaults(world, monkeypatch):
    monkeypatch.delenv("SWARM_MODE", raising=False)
    assert configured(MissionEngine(world), load_settings()) is None


def test_shadow_and_restart(world):
    w = worker(world, False)
    assert step(w)["result"] == "shadow"
    assert not w.engine.list_missions()
    assert step(worker(world), 60) is None
    assert step(worker(world, False), 61)["result"] == "shadow"


@pytest.mark.parametrize(
    "kind,data,event",
    [
        ("event", {"category": "subsystem_fault"}, "fault"),
        (
            "flight_playback",
            {
                "id": "flight1",
                "phase": "ascent",
                "assembly_id": "asm1",
                "outcome": "crash",
            },
            "crash",
        ),
        ("event", {"category": "launch", "severity": "milestone"}, "milestone"),
    ],
)
def test_event_once(world, kind, data, event):
    w = worker(world, trigger=event, source_seq=2)
    assert step(w)["result"] == "wait"
    packet(world, 2, kind, **data)
    assert step(w, 2)["result"] == "enqueued"
    assert step(worker(world), 3) is None


def test_expiry_and_cash(world):
    assert step(worker(world, max_cost_usd=101))["result"] == "wait"
    assert step(worker(world, expires_tick=0), 62)["result"] == "wait"
    assert not candidate(trigger="rfp", revenue_usd=60).eligible(
        {"tick": 1, "cash": 100}, {"rfp": {}}, 1
    )


def test_stop_during_call(world):
    async def pause(*args):
        world.set_cache("dispatch_stopped", True)
        return Decision(choice="p1", reason="margin")

    w = worker(world)
    w.model.choose.side_effect = pause
    assert step(w)["result"] == "held"
    assert not w.engine.list_missions()


def test_unknown_choice(world):
    w = worker(world)
    w.model.choose.return_value = Decision(choice="evil", reason="progress")
    with pytest.raises(ValueError):
        step(w)
    assert not w.engine.list_missions()


@pytest.mark.parametrize("change", ["expired", "cash", "stale", "epoch", "changed"])
def test_dispatch_recheck(world, change):
    step(worker(world))
    gate = AsyncMock()
    loop = ControlLoop(load_settings(), world, None, gate=gate)
    loop.swarm_live = True
    packet(
        world,
        12 if change == "expired" else 2,
        cash=10 if change == "cash" else 100,
        home_weather={"clearance": "clear"},
    )
    if change == "stale":
        world._execute(
            "UPDATE stream_packets SET received_at='2000-01-01T00:00:00+00:00'"
        )
    if change == "epoch":
        world.reset_epoch(2)
    if change == "changed":
        world.set_cache("approval:" + candidate().mid, {})
    assert asyncio.run(loop.step_once()) == 0
    gate.submit.assert_not_awaited()


def test_budget(world, capsys):
    budget = Budget(world, tuple(map(Decimal, ("1", "2", "3", "0.5"))), Decimal(249))
    charged = budget.reserve(1000000, 100)
    budget.settle(charged, {"input_tokens": 1000000, "output_tokens": 0})
    budget.alert()
    assert capsys.readouterr().out.count("budget_alert") == 1
    second = budget.reserve(50000000, 0)
    budget.settle(
        second,
        {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_input_tokens": 50000000,
        },
    )
    assert '"percent": 80' in capsys.readouterr().out
    with pytest.raises(ValueError):
        budget.reserve(50000000, 1)


@pytest.mark.parametrize(
    "mode", ["ok", "timeout", "malformed", "refusal", "max_tokens"]
)
def test_provider(world, mode, capsys):
    budget = Budget(world, (Decimal(1),) * 4, Decimal(0))
    model = Claude("fake", "static rules", budget)

    def handler(request):
        payload = json.loads(request.content)
        assert payload["system"][0]["cache_control"]["type"] == "ephemeral"
        if request.url.path.endswith("count_tokens"):
            return httpx.Response(200, json={"input_tokens": 1000})
        if mode == "timeout":
            raise httpx.ReadTimeout("timeout")
        content = (
            "bad json" if mode == "malformed" else '{"choice":"WAIT","reason":"risk"}'
        )
        return httpx.Response(
            200,
            json={
                "stop_reason": mode
                if mode in ("refusal", "max_tokens")
                else "end_turn",
                "content": [{"type": "thinking"}, {"type": "text", "text": content}]
                if mode not in ("refusal", "max_tokens")
                else [],
                "usage": {
                    "input_tokens": 50,
                    "output_tokens": 10,
                    "cache_read_input_tokens": 950,
                },
            },
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await model.choose({}, client)

    if mode in ("ok", "refusal", "max_tokens"):
        assert asyncio.run(run()).choice == "WAIT"
    else:
        with pytest.raises((httpx.ReadTimeout, ValueError)):
            asyncio.run(run())
    if mode == "timeout":
        assert budget.spent() > 1010
    else:
        assert budget.spent() == 1010
        assert '"cache_read_input_tokens": 950' in capsys.readouterr().out


def test_event_survives_provider_failure(world):
    assert step(worker(world, trigger="fault", source_seq=2))["result"] == "wait"
    packet(world, 2, "event", category="impact")
    w = worker(world, trigger="fault", source_seq=2)
    w.model.choose.side_effect = httpx.ReadTimeout("unknown")
    with pytest.raises(httpx.ReadTimeout):
        step(w, 2)
    assert step(worker(world, trigger="fault", source_seq=2), 3)["result"] == "enqueued"


def test_unresolved_order_prevents_new_spending(world):
    w = worker(world)
    step(w)
    world._execute("UPDATE missions SET status='BLOCKED'")
    another = worker(world, id="p2")
    assert step(another, 62) is None
    another.model.choose.assert_not_awaited()


def test_pre_dispatch_receipt_cannot_advance_mission(world):
    step(worker(world))
    gate = AsyncMock()
    gate.submit.return_value = {"queued": 1}
    loop = ControlLoop(load_settings(), world, None, gate=gate)
    packet(world, 2, "action_receipt", ok=True, summary="Fueled asm1")
    packet(world, 3, cash=100, home_weather={"clearance": "clear"})
    assert asyncio.run(loop.step_once()) == 0  # not enabled after restart
    loop.swarm_live = True
    assert asyncio.run(loop.step_once()) == 1
    asyncio.run(loop.step_once())
    assert loop.missions.get_mission(candidate().mid)["status"] == "RUNNING"


def test_concurrent_signals_admit_one_decision(world):
    w = worker(world)

    async def slow(*args):
        await asyncio.sleep(0)
        return Decision(choice="p1", reason="progress")

    w.model.choose.side_effect = slow

    async def race():
        return await asyncio.gather(*(w.step(None, 1) for _ in range(100)))

    results = asyncio.run(race())
    assert sum(r is not None for r in results) == 1
    assert w.model.choose.await_count == 1
    assert len(w.engine.list_missions()) == 1


def test_runtime_cap_independent_of_dev(world):
    budget = Budget(world, (Decimal(1),) * 4, Decimal(300), Decimal(2))
    budget.reserve(1000000, 0)
    with pytest.raises(ValueError):
        budget.reserve(1000001, 0)


def test_changed_cash_requires_new_decision(world):
    async def changed(*args):
        packet(world, 2, cash=80)
        return Decision(choice="p1", reason="margin")

    w = worker(world)
    w.model.choose.side_effect = changed
    assert step(w)["result"] == "held"
    assert not w.engine.list_missions()


def test_reviewed_economy_bid_through_swarm(world):
    """Manual proposal boundary between #8 and #6. No real model or game calls."""
    from datetime import datetime, timezone

    from ground_segment.economy_report import evaluate

    rfp = {
        "id": "contract-42",
        "release_tick": 1,
        "bid_deadline_tick": 10,
        "auction_mode": "reverse_auction",
        "payout": 100,
    }
    now = datetime(2026, 12, 12, 18, tzinfo=timezone.utc)
    bid = evaluate(rfp, 2, 50, 100, now)
    assert bid["bid"] and bid["ask_payout"] == 60
    action = {
        "kind": "submit_rfp_bid",
        "rfp_id": rfp["id"],
        "ask_payout": bid["ask_payout"],
    }
    world.record_market(1, "rfps", {"tick": 1, "rfps": [dict(rfp, bid_count=0)]})
    w = worker(
        world,
        trigger="rfp",
        snapshot_tick=1,
        max_cost_usd=int(bid["cost"]),
        revenue_usd=int(bid["ask_payout"]),
        expires_tick=rfp["bid_deadline_tick"] - 1,
        spec={"steps": [{"name": "bid", "actions": [action]}]},
    )
    assert step(w)["result"] == "enqueued"
    gate = AsyncMock()
    gate.submit.return_value = {"queued": 1}
    loop = ControlLoop(load_settings(), world, None, gate=gate)
    loop.swarm_live = True
    assert asyncio.run(loop.step_once()) == 1
    assert gate.submit.await_args.kwargs["actions"] == [action]
    packet(world, 3, "action_receipt", ok=True, summary="bid accepted contract-42")
    assert asyncio.run(loop.step_once()) == 0
    assert w.engine.get_mission(candidate().mid)["status"] == "DONE"
    assert gate.submit.await_count == 1


def test_recorded_signals():
    from pathlib import Path

    from ground_segment.orchestrator import signals

    rows = json.loads(
        (Path(__file__).parent / "data/recorded_signals.json").read_text()
    )
    triggers = signals(
        [
            {"seq": seq, "kind": kind, "payload_json": json.dumps(d)}
            for seq, kind, d in rows
        ]
    )
    assert len(triggers["fault"]) == 32
    assert len(triggers["milestone"]) == 3
    assert not signals(
        [{"seq": 9, "kind": "event", "payload_json": '{"category":"rfp_opened"}'}]
    )


@pytest.mark.parametrize(
    "outcome,status", [("success", "DONE"), ("failed_orbit", "BLOCKED")]
)
def test_multistep_gate(world, outcome, status):
    from ground_segment.missions import launch_step

    fuel = {
        "name": "fuel",
        "actions": [
            {"kind": "refuel_assembly", "assembly_id": "asm1", "lox_tonnes": 1}
        ],
    }
    launch = launch_step(
        [
            {
                "kind": "launch_transit",
                "assembly_id": "asm1",
                "destination_node": "leo_equatorial",
                "launch_azimuth_deg": 87.5,
            }
        ],
        "asm1",
    )
    w = worker(world, spec={"steps": [fuel, launch]})
    from ground_segment.approvals import approve

    assert step(w)["result"] == "proposed"
    assert not w.engine.list_missions()
    approve(w.engine, candidate().mid, "operator")
    gate = AsyncMock()
    gate.submit.return_value = {"queued": 1}
    loop = ControlLoop(load_settings(), world, None, gate=gate)
    loop.swarm_live = True
    assert asyncio.run(loop.step_once()) == 1
    assert asyncio.run(loop.step_once()) == 0
    assert gate.submit.await_count == 1
    packet(world, 2, "action_receipt", ok=True, summary="refueled asm1")
    assert asyncio.run(loop.step_once()) == 1
    assert gate.submit.await_args.kwargs["actions"] == launch["actions"]
    packet(world, 3, "action_receipt", ok=True, summary="launched asm1")
    packet(
        world,
        4,
        "flight_playback",
        id="flight",
        assembly_id="asm1",
        phase="ascent",
        outcome=outcome,
    )
    assert asyncio.run(loop.step_once()) == 0
    assert w.engine.get_mission(candidate().mid)["status"] == status
    assert gate.submit.await_count == 2


def test_assembly_required_even_without_link():
    assert not ControlLoop.is_directive_ready(
        {"require_assembly_id": "missing"}, {"assemblies": []}
    )[0]


def test_resources_do_not_freeze_unrelated_repayment(world):
    step(worker(world))
    world._execute("UPDATE missions SET status='BLOCKED'")
    spec = {
        "steps": [{"name": "repay", "actions": [{"kind": "repay_credit", "amount": 5}]}]
    }
    w = worker(world, id="repay", spec=spec)
    w.model.choose.return_value = Decision(choice="repay", reason="progress")
    assert step(w, 62)["result"] == "enqueued"


def test_human_order_conflict(world):
    world.enqueue_directive(
        idempotency_key="other", actions=candidate().spec["steps"][0]["actions"]
    )
    w = worker(world)
    assert step(w) is None
    w.model.choose.assert_not_awaited()


def test_approval_permissions_and_revalidation(world, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from ground_segment.approvals import routes

    monkeypatch.setenv("SWARM_APPROVAL_USD", "50")
    monkeypatch.setenv("SWARM_WRITE_KEY", "test-only")
    w = worker(world)
    assert step(w)["result"] == "proposed"
    app = FastAPI()
    routes(app, world, w.engine)
    from types import SimpleNamespace

    app.state.writer = SimpleNamespace(valid=lambda: True)
    c = TestClient(app)
    url = "/swarm/approve/" + candidate().mid
    assert c.get("/swarm/pending").status_code == 403
    c.headers.update({"X-Swarm-Write-Key": "test-only", "X-Approver": "ops"})
    assert len(c.get("/swarm/pending").json()) == 1
    monkeypatch.setenv("SWARM_MODE", "shadow")
    assert c.post(url).status_code == 409
    monkeypatch.setenv("SWARM_MODE", "live")
    packet(world, 2, cash=10)
    assert c.post(url).status_code == 409
    packet(world, 11, cash=100)
    assert c.post(url).status_code == 409 and not w.engine.list_missions()


def test_operator_stop_and_unattended(world, monkeypatch):
    from fastapi.testclient import TestClient

    from ground_segment.swarm_status import observer_app

    monkeypatch.setenv("SWARM_WRITE_KEY", "ops")
    c = TestClient(observer_app(world, "reader"))
    assert (
        c.post("/swarm/stop", headers={"X-Internal-Key": "reader"}).status_code == 403
    )
    c.headers.update({"X-Swarm-Write-Key": "ops"})
    assert c.post("/swarm/stop").json()["paused"]
    w = worker(world)
    assert step(w) is None
    w.model.choose.assert_not_awaited()
    assert not c.post("/swarm/resume").json()["paused"]
    monkeypatch.setenv("SWARM_UNATTENDED_AT", "2020-01-01T00:00:00Z")
    assert step(w)["result"] == "wait"
    w.model.choose.assert_not_awaited()
    from ground_segment.policy import allowed

    assert allowed({"steps": [{"actions": [{"kind": "repair_assembly"}]}]})
    assert not allowed({"steps": [{"actions": [{"kind": "launch_transit"}]}]})
    budget = Budget(world, (Decimal(1),) * 4, Decimal(0), Decimal(1))
    with pytest.raises(ValueError):
        budget.reserve(500001, 0)
    world.set_cache("swarm_spend", 400000)
    budget.alert()
    assert world.get_cache("dispatch_stopped")["data"]


def test_stop_repeated_failures_and_stale_stream(world):
    w = worker(world)
    w.model.choose.side_effect = ValueError("bad provider reply")
    for _ in range(3):
        with pytest.raises(ValueError):
            step(w)
    assert step(w) is None
    assert world.get_cache("swarm_stop_reason")["data"] == "provider_errors"
    world.set_cache("dispatch_stopped", False)
    world._execute("UPDATE stream_packets SET received_at='2020-01-01T00:00:00+00:00'")
    assert step(w) is None
    assert world.get_cache("swarm_stop_reason")["data"] == "stale_telemetry"
