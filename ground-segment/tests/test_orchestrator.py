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
                                {"kind": "refuel_assembly", "assembly_id": "asm1"}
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
        if mode == "max_tokens":
            assert world.get_cache("swarm_truncated")["data"] == 1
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

    from ground_segment.economy_report import evaluate

    rfp = {
        "id": "contract-42",
        "release_tick": 1,
        "bid_deadline_tick": 10,
        "auction_mode": "reverse_auction",
        "payout": 100,
    }
    bid = evaluate(rfp, 2, 50, 100)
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


def test_econ_check_gates_swarm_proposals(world, monkeypatch, capsys):
    """Issue 96: reserve floor and spend envelopes decide what the swarm may even consider."""
    import json

    from ground_segment.gate import econ_ok, econ_record, econ_spent

    monkeypatch.setenv("SWARM_RESERVE_USD", "400000")
    fuel = candidate(max_cost_usd=160_000, revenue_usd=0)
    rich, poor = {"tick": 2, "cash": 3_000_000}, {"tick": 2, "cash": 500_000}
    assert econ_ok(world, poor, fuel) is None                       # 500k - 160k is under the 400k reserve
    assert econ_ok(world, rich, fuel) == {"launch": 160_000}
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if '"econ_check"' in x]
    assert [x["ok"] for x in lines] == [False, True] and "reserve" in lines[0]["why"] and lines[1]["envelope"] == "launch"
    # approved spend accumulates: two fuel loads fit the $400k launch envelope, the third does not
    econ_record(world, fuel, {"launch": 160_000})
    econ_record(world, fuel, {"launch": 160_000})
    assert econ_spent(world, 1) == {"launch": 320_000} and econ_ok(world, rich, fuel) is None
    # free proposals pass; a paid proposal whose actions fit no envelope is refused
    assert econ_ok(world, poor, candidate(max_cost_usd=0)) == {}
    odd = candidate(max_cost_usd=5, spec={"steps": [{"name": "x", "actions": [{"kind": "mystery"}]}]})
    assert econ_ok(world, rich, odd) is None
    # an RFP bid reserves cost + bond, but only the bond (10% of the ask) counts against the $100k bond envelope
    bid = candidate(max_cost_usd=178_500, spec={"steps": [{"name": "bid", "actions": [
        {"kind": "submit_rfp_bid", "rfp_id": "r", "ask_payout": 285_000}]}]})
    assert econ_ok(world, rich, bid) == {"rfp_bond": 28_500.0}


def test_swarm_never_offers_a_proposal_that_breaks_the_reserve(world, monkeypatch):
    monkeypatch.setenv("SWARM_RESERVE_USD", "400000")
    w = worker(world, live=False)                                    # cash 100, cost 60: far under the reserve
    assert step(w)["result"] == "wait" and step(w, now=100) is not None
    assert world.get_cache("swarm_last_decision")["data"]["summary"]["proposals"] == []
    w.model.choose.assert_not_called()                               # nothing eligible, so no model call is paid for
    packet(world, 2, cash=3_000_000)
    assert step(w, now=200)["result"] == "shadow"
    assert not econ_spent_any(world)                                 # shadow mode records no spend


def econ_spent_any(db):
    from ground_segment.gate import econ_spent

    return econ_spent(db, 1)


def test_live_approval_counts_against_its_envelope(world):
    assert step(worker(world))["result"] == "enqueued"
    assert econ_spent_any(world) == {"launch": 60}


def test_endgame_check_gates_swarm_proposals(world, capsys):
    """Issue 97: end-of-match rules apply to every proposal, including free ones."""
    import json

    from ground_segment.gate import endgame_ok

    def prop(*actions):
        return candidate(max_cost_usd=0, spec={"steps": [{"name": "s", "actions": list(actions)}]})

    lh2 = {"kind": "spot_trade", "node_id": "earth", "commodity": "lh2", "delta_tonnes": 16}
    launch = {"kind": "launch_transit", "assembly_id": "asm1"}
    mid, late = {"tick": 2_000}, {"tick": 10_080 - 600}
    assert not endgame_ok(mid, prop(lh2))                    # LH2 boils off: never buy it without the launch that burns it
    assert endgame_ok(mid, prop(lh2, launch))
    assert endgame_ok(mid, prop(lh2, {"kind": "refuel_assembly", "assembly_id": "asm1"}))   # the planner's fuel mission
    line = json.loads([x for x in capsys.readouterr().out.splitlines() if '"endgame_check"' in x][0])
    assert line["ok"] is False and line["action"] == "spot_trade" and "LH2" in line["why"] and line["ticks_left"] == 8_080
    bid = prop({"kind": "submit_rfp_bid", "rfp_id": "r", "ask_payout": 1})
    dump = prop({"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": -50})
    repay = prop({"kind": "repay_credit", "amount": 1.0})
    assert endgame_ok(mid, bid) and endgame_ok(mid, dump)
    assert not endgame_ok(late, bid) and not endgame_ok(late, dump)   # last 600 ticks: no new bids, no stockpile dumps
    assert endgame_ok(late, repay) and endgame_ok(late, candidate())  # repaying debt and refuelling stay allowed


def test_swarm_drops_a_stockpile_dump_in_the_endgame(world):
    w = worker(world, live=False, expires_tick=20_000)
    packet(world, 10_080 - 500, cash=100)
    assert step(w)["result"] == "shadow"                              # the default refuel proposal is still offered
    dump = {"steps": [{"name": "s", "actions": [{"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": -5}]}]}
    w2 = worker(world, live=False, expires_tick=20_000, spec=dump)
    assert step(w2, now=100)["result"] == "wait"
    w2.model.choose.assert_not_called()


def test_human_approved_spend_counts_against_its_envelope(world, monkeypatch):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from ground_segment.approvals import routes

    monkeypatch.setenv("SWARM_APPROVAL_USD", "50")
    monkeypatch.setenv("SWARM_WRITE_KEY", "test-only")
    monkeypatch.setenv("SWARM_MODE", "live")
    w = worker(world)
    assert step(w)["result"] == "proposed" and econ_spent_any(world) == {}
    app = FastAPI()
    routes(app, world, w.engine)
    app.state.writer = SimpleNamespace(valid=lambda: True)
    c = TestClient(app)
    c.headers.update({"X-Swarm-Write-Key": "test-only", "X-Approver": "ops"})
    assert c.post("/swarm/approve/" + candidate().mid).status_code == 200
    assert econ_spent_any(world) == {"launch": 60}


@pytest.mark.parametrize("human", [True, False])
def test_reserve_changed_after_selection(world, monkeypatch, human):
    from ground_segment.approvals import approve

    w = worker(world)
    mid = candidate().mid
    if human:
        monkeypatch.setenv("SWARM_APPROVAL_USD", "50")
        assert step(w)["result"] == "proposed"
        monkeypatch.setenv("SWARM_RESERVE_USD", "50")
        with pytest.raises(ValueError, match="Budget"):
            approve(w.engine, mid, "ops")
    else:
        async def change_reserve(*args):
            monkeypatch.setenv("SWARM_RESERVE_USD", "50")
            return Decision(choice="p1", reason="margin")

        w.model.choose.side_effect = change_reserve
        assert step(w)["result"] == "held"
    assert not world.get_cache("approval:" + mid)
    assert not w.engine.list_missions()


@pytest.mark.parametrize("status,keep", [(400, False), (401, False), (408, True),
                                         (409, True), (429, True), (500, True), (None, False)])
def test_budget_on_request_failure(world, status, keep):
    budget = Budget(world, (Decimal(1),) * 4, Decimal(0))
    prior = budget.reserve(10, 5)
    model = Claude("fixture", "fixture", budget)

    def handle(request):
        if request.url.path.endswith("count_tokens"):
            return httpx.Response(200, json={"input_tokens": 100})
        payload = json.loads(request.content)
        assert payload["output_config"]["format"]["type"] == "json_schema"
        assert payload["output_config"]["effort"] == "low"
        if status is None:
            raise httpx.ConnectError("before sending")
        return httpx.Response(status)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            await model.choose({}, client)

    with pytest.raises(httpx.HTTPError):
        asyncio.run(run())
    assert budget.spent() > prior if keep else budget.spent() == prior


def test_external_budget_requires_write_key_and_stops(world, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from ground_segment.approvals import routes
    from ground_segment.swarm_status import snapshot

    app = FastAPI()
    routes(app, world)
    monkeypatch.setenv("SWARM_WRITE_KEY", "fixture")
    c = TestClient(app)
    url = "/swarm/budget"
    assert c.post(url, json={"external_usd": 400}).status_code == 403
    c.headers["X-Swarm-Write-Key"] = "fixture"
    assert c.post(url, json={"external_usd": -1}).status_code == 422
    assert c.post(url, json={"external_usd": 400}).status_code == 200
    assert c.post(url, json={"external_usd": 399}).status_code == 409
    assert snapshot(world)["external_usd"] == 400 and snapshot(world)["paused"]
    budget = Budget(world, (Decimal(1),) * 4, Decimal(0))
    with pytest.raises(ValueError, match="exhausted"):
        budget.reserve(101_000_000, 1)


def test_chat_releases_rejected_reservation(world):
    budget = Budget(world, (Decimal(1),) * 4, Decimal(0))
    reserved = budget.reserve(100, 100)
    world.set_cache("chat_spend", 25 + reserved)

    async def run():
        transport = httpx.MockTransport(lambda request: httpx.Response(400))
        async with httpx.AsyncClient(transport=transport) as client:
            await budget.post_reserved(client, "https://fixture.invalid", reserved, chat=True)

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(run())
    assert budget.spent() == 0
    assert world.get_cache("chat_spend")["data"] == 25
