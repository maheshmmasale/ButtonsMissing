"""Architecture 2 specialists + hash-chained agent audit. Synthetic ledger only, no live calls."""

import asyncio
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from ground_segment.audit import AuditLog, check_decision, redact, verify
from ground_segment.db import GroundStore
from ground_segment.missions import MissionEngine
from ground_segment.orchestrator import Decision, Orchestrator
from ground_segment.specialists import SpecialistPool

SITE = {
    "id": "earth_pacific_sea_alpha",
    "lat_deg": 0.05,
    "min_azimuth_deg": 0.0,
    "max_azimuth_deg": 180.0,
}
CFG = {"home_site": SITE, "target_shell": "leo_equatorial", "fuel_cost_usd": 160000}
STARTER = "asm_starter_lifter_1"


def pulse(db, seq, cash=3_900_000, debt=0.0, fuel=0.0, weather="clear", **asm):
    a = dict(
        {
            "assembly_id": STARTER,
            "node_id": SITE["id"],
            "in_transit": False,
            "health": 1.0,
            "fuel_t": fuel,
            "has_fault": False,
        },
        **asm,
    )
    db.persist_packet(
        1,
        {
            "tick": seq,
            "seq": seq,
            "kind": "telemetry_pulse",
            "data": {
                "tick": seq,
                "cash": cash,
                "credit_debt": debt,
                "command_queue_len": 0,
                "home_weather": {"clearance": weather},
                "assemblies": [a],
            },
        },
    )


def packet(db, seq, kind, **data):
    db.persist_packet(
        1, {"tick": seq, "seq": seq, "kind": kind, "data": dict(data, tick=seq)}
    )


@pytest.fixture
def db(tmp_path):
    store = GroundStore(db_path=str(tmp_path / "swarm.db"))
    store.reset_epoch(1)
    yield store
    store.close()


def latest(db):
    from ground_segment.gate import fresh_pulse

    return fresh_pulse(db, 1)


def ids(db, cfg=CFG):
    return [p.id for p in SpecialistPool(cfg)(db, 1, latest(db), {"heartbeat": []})]


def test_mission_planner_fuels_empty_starter(db):
    pulse(db, 1, fuel=0.0)
    props = SpecialistPool(CFG)(db, 1, latest(db), {"heartbeat": []})
    fuel = [p for p in props if p.id.startswith("fuel")]
    assert len(fuel) == 1
    kinds = [a["kind"] for step in fuel[0].spec["steps"] for a in step["actions"]]
    assert kinds == ["spot_trade", "spot_trade", "spot_trade", "refuel_assembly"]
    assert not any(i.startswith("launch") for i in ids(db))  # no launch while empty


def test_launch_needs_human_qualification_and_uses_corridor_azimuth(db):
    pulse(db, 1, fuel=520.0)
    assert not any(i.startswith("launch") for i in ids(db))
    db.set_cache(
        "flight_qualified",
        {
            "assembly_id": STARTER,
            "program": "ascent_v1",
            "bound": True,
            "site_bound": True,
            "site_qualified": True,
            "epoch": 1,
            "set_at_seq": 1,
        },
    )
    props = SpecialistPool(CFG)(db, 1, latest(db), {"heartbeat": []})
    launch = next(p for p in props if p.id.startswith("launch"))
    step = launch.spec["steps"][0]
    act = step["actions"][0]
    assert step["require_weather"].startswith("clear") and not act["weather_override"]
    assert act["destination_node"] == "leo_equatorial"
    assert (
        abs(act["launch_azimuth_deg"] - 87.5) < 0.6
        or abs(act["launch_azimuth_deg"] - 92.5) < 0.6
    )
    assert step["evidence"] == {
        "kind": "flight_playback",
        "match": {"assembly_id": STARTER, "phase": "ascent"},
        "success": {"outcome": "success"},
    }


def test_flight_engineer_grounds_launches_after_failure_until_requalified(db):
    pulse(db, 1, fuel=520.0)
    db.set_cache(
        "flight_qualified",
        {
            "assembly_id": STARTER,
            "program": "ascent_v1",
            "bound": True,
            "site_bound": True,
            "site_qualified": True,
            "epoch": 1,
            "set_at_seq": 1,
        },
    )
    packet(
        db,
        2,
        "flight_playback",
        id="flt-1",
        assembly_id=STARTER,
        phase="ascent",
        outcome="failed",
        diagnostic="max-Q exceeded",
    )
    pulse(db, 3, fuel=520.0)
    pool = SpecialistPool(CFG)
    assert not any(
        p.id.startswith("launch") for p in pool(db, 1, latest(db), {"heartbeat": []})
    )
    assert pool.last_report["grounded"]["flight_id"] == "flt-1"
    assert pool.last_report["vetoed"][0]["by"] == "flight_engineer"
    db.set_cache(
        "flight_qualified",
        {
            "assembly_id": STARTER,
            "program": "ascent_v2",
            "bound": True,
            "site_bound": True,
            "site_qualified": True,
            "epoch": 1,
            "set_at_seq": 3,
        },
    )
    assert any(
        p.id.startswith("launch") for p in pool(db, 1, latest(db), {"heartbeat": []})
    )


def test_trader_and_fdir(db):
    pulse(db, 1, cash=2_000_000, debt=400_000, fuel=520.0, has_fault=True)
    props = {p.id: p for p in SpecialistPool(CFG)(db, 1, latest(db), {"heartbeat": []})}
    repay = next(p for i, p in props.items() if i.startswith("repay"))
    assert repay.spec["steps"][0]["actions"][0] == {
        "kind": "repay_credit",
        "amount": 400000.0,
    }
    assert any(i.startswith("repair") for i in props)
    pulse(db, 2, cash=520_000, debt=400_000, fuel=520.0)  # cash - reserve below minimum
    assert not any(i.startswith("repay") for i in ids(db))


def test_strategist_directive_filters_and_caps(db):
    pulse(db, 1, cash=2_000_000, debt=400_000, fuel=0.0, has_fault=False)
    db.set_cache(
        "swarm_directive",
        {"enabled": ["mission_planner", "fdir"], "risk_cap_usd": 100_000},
    )
    pool = SpecialistPool(CFG)
    got = [p.id for p in pool(db, 1, latest(db), {"heartbeat": []})]
    assert not any(i.startswith("repay") for i in got)  # trader disabled
    assert not any(i.startswith("fuel") for i in got)  # 160k > 100k cap
    assert any(v["by"] == "strategist" for v in pool.last_report["vetoed"])
    pulse(db, 2, fuel=0.0, has_fault=True)
    got = ids(db)
    assert any(i.startswith("repair") for i in got)
    assert not any(i.startswith("fuel") for i in got)


def run_cycle(db, choice):
    model = AsyncMock()
    model.choose.return_value = Decision(choice=choice, reason="progress")
    audit = AuditLog(db)
    orch = Orchestrator(
        MissionEngine(db), model, SpecialistPool(CFG), live=True, audit=audit
    )
    return orch, asyncio.run(orch.step(None, 1)), audit


def test_orchestrator_with_specialists_enqueues_and_audits(db, monkeypatch):
    monkeypatch.setenv("SWARM_APPROVAL_USD", "200000")
    pulse(db, 1, fuel=0.0)
    choice = next(
        p.id for p in SpecialistPool(CFG)(db, 1, latest(db), {"heartbeat": []})
    )
    orch, rec, audit = run_cycle(db, choice)
    assert rec["result"] == "enqueued"
    assert orch.engine.get_mission(f"swarm-1-{choice}")
    rows = audit.rows()
    assert [r["kind"] for r in rows] == ["decision"]
    body = json.loads(rows[0]["record_json"])
    assert body["candidates"][0]["spec"]["steps"][0][
        "actions"
    ]  # full spec kept for offline re-checks
    assert body["specialists"]["generated"]["mission_planner"] == [choice]
    report = verify(db)
    assert report["ok"], report


def test_audit_detects_tampering_and_deletion(db):
    a = AuditLog(db)
    for i in range(3):
        a.append("swarm", "note", {"i": i})
    assert verify(db)["ok"]
    db._execute("UPDATE agent_audit SET record_json=? WHERE audit_id=2", ('{"i":99}',))
    assert any("hash mismatch" in p for p in verify(db)["problems"])
    db._execute("DELETE FROM agent_audit WHERE audit_id=2")
    assert any("breaks the chain" in p for p in verify(db)["problems"])


def test_check_decision_flags_inconsistent_choices():
    bad = {
        "candidates": [{"id": "a", "max_cost_usd": 10, "spec": {"steps": []}}],
        "decision": {"choice": "zzz"},
        "summary": {"cash": 100},
        "result": "enqueued",
    }
    assert any("not an offered candidate" in p for p in check_decision(bad))
    assert (
        check_decision(
            {
                "candidates": [],
                "decision": {"choice": "WAIT"},
                "summary": {},
                "result": "wait",
            }
        )
        == []
    )


def test_audit_redacts_secrets():
    r = redact(
        {
            "api_key": "x",
            "nested": {"note": "token sr-abcdef1234567890 here", "x-api-key": "y"},
        }
    )
    assert r["api_key"] == "[REDACTED]" and r["nested"]["x-api-key"] == "[REDACTED]"
    assert "sr-abc" not in r["nested"]["note"]


def test_audit_not_exposed_via_api():
    api = (
        Path(__file__).resolve().parents[1] / "ground_segment" / "api.py"
    ).read_text()
    assert "agent_audit" not in api and "audit" not in re.findall(
        r'@app\.\w+\("([^"]+)"', api
    )


def test_replacement_in_shadow(db, monkeypatch):
    from ground_segment.config import load_settings
    from ground_segment.orchestrator import configured

    monkeypatch.setenv("SWARM_MODE", "shadow")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")
    monkeypatch.setenv(
        "SWARM_CONFIG_JSON",
        json.dumps(
            {
                "rates": [8, 40, 10, 0.2],
                "external_usd": 0,
                "cap_usd": 5,
                "static_specs": "test",
                "specialists": CFG,
            }
        ),
    )
    pulse(db, 1, assembly_id="asm-xyz", label="Starter Lifter Mk-I #2")
    worker = configured(MissionEngine(db), load_settings())
    worker.model = AsyncMock()
    worker.model.choose.return_value = Decision(
        choice="fuel-asm-xyz", reason="progress"
    )
    assert asyncio.run(worker.step(None, 1))["result"] == "shadow"
    assert not db.list_directives() and not worker.engine.list_missions()
    assert verify(db)["ok"]
    pulse(db, 2, assembly_id="asm-xyz", label="Other")
    assert not ids(db)
    monkeypatch.setenv("SWARM_MODE", "live")
    monkeypatch.setenv("INTERNAL_API_KEY", "fake")
    with pytest.raises(ValueError, match="shadow review"):
        configured(MissionEngine(db), load_settings())


def test_shadow_database(monkeypatch):
    import os

    from ground_segment.shadow import ShadowStore

    url = os.getenv("SHADOW_TEST_PG_URL")
    if not url:
        pytest.skip("needs throwaway shadow database")
    source = GroundStore(url)
    source._execute("CREATE SCHEMA IF NOT EXISTS swarm_shadow")
    source.reset_epoch(1)
    pulse(source, 1)
    source.record_market(1, "macro", {"tick": 1, "macro_economy": {"sectors": {}}})
    monkeypatch.setenv("PGOPTIONS", "-c search_path=swarm_shadow")
    store = ShadowStore(url)
    try:
        assert latest(store)["cash"] == 3900000
        assert store.market_history("macro")[0]["tick"] == 1
        source._execute(
            "ALTER TABLE market_snapshots RENAME COLUMN payload TO payload_json"
        )
        source._execute(
            "ALTER TABLE market_snapshots RENAME COLUMN recorded_at TO captured_at"
        )
        source._execute("ALTER TABLE market_snapshots DROP COLUMN epoch")
        assert store.market_history("macro")[0]["tick"] == 1
        source._execute(
            "UPDATE market_snapshots SET captured_at='2000-01-01T00:00:00+00:00'"
        )
        assert not store.market_history("macro")
        store.set_cache("probe", 1)
        assert not source.get_cache("probe")
        assert not MissionEngine(store).list_missions()
        assert verify(store)["ok"]
    finally:
        store.close()
        source.close()


def test_recorded_rfp_shadow(db):
    # Replay the recorded terms at release with a hypothetical qualified delivery quote.
    snapshot = json.loads(
        (Path(__file__).parent / "data/recorded_rfp.json").read_text()
    )
    contract = snapshot["rfps"][0]
    rid = contract["id"]
    tick = contract["release_tick"]
    pulse(db, tick, fuel=520)
    db.record_market(1, "rfps", dict(snapshot, tick=tick))
    quote = {"epoch": 1, "qualified": True, "cost_usd": 150000, "completion_tick": 5500}
    provider = SpecialistPool(dict(CFG, delivery_quotes={rid: quote}))
    events = {"rfp": {rid: tick}}
    assert not SpecialistPool(CFG)(db, 1, latest(db), events)
    assert not SpecialistPool(
        dict(CFG, delivery_quotes={rid: quote}, reserve_usd=3900000)
    )(db, 1, latest(db), events)
    (bid,) = provider(db, 1, latest(db), events)
    assert bid.max_cost_usd == 178500 and bid.revenue_usd == 180000
    assert not bid.eligible(dict(latest(db), cash=100), events, 1)
    assert not bid.eligible(
        dict(latest(db), tick=contract["bid_deadline_tick"]), events, 1
    )
    assert not bid.eligible(latest(db), {"rfp": {rid: tick - 1}}, 1)
    step = bid.spec["steps"][0]
    assert MissionEngine._receipt_matches(
        step, "key", {"summary": "bid accepted " + rid}
    )
    assert not MissionEngine._receipt_matches(
        step, "key", {"summary": "bid accepted another"}
    )
    model = AsyncMock()
    model.choose.return_value = Decision(choice=bid.id, reason="margin")
    worker = Orchestrator(MissionEngine(db), model, provider)
    result = asyncio.run(worker.step(None, now=1))
    assert result["result"] == "shadow" and result["decision"]["choice"] == bid.id
    assert not db.list_directives()
    assert asyncio.run(worker.step(None, now=2)) is None
    quote["qualified"] = False
    assert not provider(db, 1, latest(db), events)


def test_qualified_kit_sequence(db):
    pulse(db, 1)
    q = {
        "assembly_id": STARTER,
        "program": "asc",
        "epoch": 1,
        "site_bound": True,
        "site_qualified": True,
        "bound": True,
        "kit_id": "kit-1",
        "payload_qualified": True,
    }
    db.set_cache("flight_qualified", q)
    (p,) = SpecialistPool(CFG)(db, 1, latest(db), {"heartbeat": []})
    assert p.eligible(latest(db), {"heartbeat": []}, 1)
    steps = p.spec["steps"]
    assert [s["name"] for s in steps[-3:]] == ["fuel", "launch", "deploy"]
    assert steps[-2]["actions"][0]["kits"] == ["kit-1"]
    assert (
        sum(v for k, v in steps[-3]["actions"][0].items() if k.endswith("_tonnes"))
        <= 520
    )
    db.set_cache("flight_qualified", dict(q, site_bound=False))
    assert not any(i.startswith("launch") for i in ids(db))


def test_transfer_exact_departure(db):
    pulse(db, 1, node_id="leo_equatorial")
    transfer = {
        "assembly_id": STARTER,
        "qualified": True,
        "epoch": 1,
        "departure_tick": 1,
        "origin": "leo_equatorial",
        "destination": "geo_ring",
        "hours": [4, 5, 6],
        "position": [7000, 0, 0],
        "velocity": [0, 7.546, 0],
        "target_position": [0, 42164, 0],
        "target_velocity": [-3.075, 0, 0],
        "available_km_s": 10,
        "max_cost_usd": 2000,
    }
    db.set_cache("swarm_directive", {"transfer": transfer})
    (p,) = SpecialistPool(CFG)(db, 1, latest(db), {"heartbeat": []})
    assert p.spec["steps"][0]["actions"][0]["tof_hours"] in transfer["hours"]
    pulse(db, 2, node_id="leo_equatorial")
    assert not ids(db)


def test_review_receipt_and_advisory_only(db):
    plan = {
        "epoch": 1,
        "assembly_id": STARTER,
        "site_id": "edge-1",
        "site_qualified": True,
        "kit_cost_ceiling_usd": 302000,
        "estimated_gross_per_tick": 1146,
        "reserve_usd": 1000000,
        "payload_t": 11.6,
    }
    db.persist_packet(
        1,
        {
            "seq": 1,
            "tick": 1,
            "kind": "action_receipt",
            "data": {
                "ok": True,
                "summary": f"bound Edge Site Autonomy 'site' (edge-1) to {STARTER} (active)",
            },
        },
    )
    pulse(db, 2, fuel=519)
    model = AsyncMock()
    model.choose.return_value = Decision(choice="REVIEW", reason="progress")
    pool = SpecialistPool(dict(CFG, flight_review=plan))
    w = Orchestrator(MissionEngine(db), model, pool)
    rec = asyncio.run(w.step(None, 1))
    assert rec["result"] == "review_only" and not w.engine.list_missions()
    assert pool.review["bindings"]["site"] == 1 and "bound" in pool.review["missing"]
    assert pool.review["estimated_kit_payback_ticks"] == 264
    asyncio.run(w.step(None, 65))
    model.choose.assert_awaited_once()
    plan["epoch"] = 2
    assert not pool(db, 1, latest(db), {"heartbeat": []}) and pool.review is None


def test_repeat_fuel_after_done(db):
    pulse(db, 1)
    pool = SpecialistPool(CFG)
    p = pool(db, 1, latest(db), {"heartbeat": []})[0]
    MissionEngine(db).create_mission(p.mid, p.spec)
    db._execute("UPDATE missions SET status='DONE'")
    pulse(db, 2)
    model = AsyncMock()
    model.choose.return_value = Decision(choice="WAIT", reason="risk")
    rec = asyncio.run(Orchestrator(MissionEngine(db), model, pool).step(None, 1))
    assert rec["summary"]["proposals"][0]["id"] == p.id + "-2"


def test_review_needs_latest_matching_bindings(db):
    from ground_segment.readiness import review
    from ground_segment.specialists import world_from_store

    plan = {
        "epoch": 1,
        "assembly_id": STARTER,
        "site_id": "edge-1",
        "site_qualified": True,
        "kit_cost_ceiling_usd": 302000,
        "estimated_gross_per_tick": 1146,
        "reserve_usd": 1000000,
        "payload_t": 11.6,
        "ascent_id": "gnc-1",
        "ascent_pass": True,
        "kit_id": "kit",
        "payload_qualified": True,
        "program": "asc",
    }
    db.persist_packet(
        1,
        {
            "seq": 1,
            "tick": 1,
            "kind": "action_receipt",
            "data": {
                "ok": True,
                "created_id": "kit",
                "summary": "built 'test kit' (kit)",
            },
        },
    )
    for seq, name in enumerate(
        [
            "Edge Site Autonomy 'site' (edge-1)",
            "Ascent GNC 'asc' (gnc-1)",
            "Ascent GNC 'other' (gnc-2)",
        ],
        1,
    ):
        db.persist_packet(
            1,
            {
                "seq": seq + 1,
                "tick": seq,
                "kind": "action_receipt",
                "data": {"ok": True, "summary": f"bound {name} to {STARTER}"},
            },
        )
        w = world_from_store(
            db,
            1,
            {"tick": seq, "cash": 2000000, "assemblies": [{"assembly_id": STARTER}]},
        )
        review(db, w, plan)
        assert bool(w.qualified) == (seq == 2)
