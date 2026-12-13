"""End-to-end org cycle on a synthetic ledger: pulse -> VP handling -> CFO scoring -> approvals. Shadow only."""

from __future__ import annotations

from ground_segment.db import GroundStore
from ground_segment.org import constants as k
from ground_segment.org import strategist
from ground_segment.org.agents import Company
from ground_segment.org.portal import render_html, snapshot
from ground_segment.org.pulse import pulse
from ground_segment.org.store import OrgStore
from ground_segment.org.world import build_facts

US = "co-36923"


def ledger(tmp_path, cash=3_100_000, fuel=519.9, rfp_open=False):
    db = GroundStore(db_path=str(tmp_path / "l.db"))
    db.reset_epoch(1)
    db.update_hello_metadata(US, "earth_pacific_sea_alpha", 100)
    for seq, tick in ((1, 100), (2, 101)):
        db.persist_packet(1, {"tick": tick, "seq": seq, "kind": "telemetry_pulse", "data": {
            "tick": tick, "cash": cash, "credit_debt": 0.0, "beamed_power_revenue_usd": 0.0, "orbital_compute_revenue_usd": 0.0,
            "home_weather": {"clearance": "clear"}, "in_transit_count": 0,
            "assemblies": [{"assembly_id": "asm-2", "label": "Lifter 2", "node_id": "earth_pacific_sea_alpha", "in_transit": False,
                            "health": 1.0, "fuel_t": fuel, "has_fault": False}]}})
    db.persist_packet(1, {"tick": 90, "seq": 3, "kind": "flight_playback", "data": {"id": "flt-1", "tick": 90, "assembly_id": "asm-1",
                                                                                    "phase": "ascent", "outcome": "success"}})
    db.record_market(1, "leaderboard", {"tick": 101, "leaderboard": [
        {"rank": 1, "score": {"company_id": "co-x", "name": "X", "net_economic_value": 9e6}},
        {"rank": 2, "score": {"company_id": US, "name": "ButtonsMissing", "net_economic_value": 3.3e6, "cash": cash,
                              "earth_orbit_achieved": True, "rud_count": 1, "dsn_downlink_cost": 98407.0, "contracts_completed": 0,
                              "utility_revenue": 0.0, "fleet_value": 199089.0, "infrastructure_value": 0.0}}]})
    db.record_market(1, "macro", {"tick": 101, "macro_economy": {"sectors": {
        "beamed_energy": {"clearing_price_usd": 390.0, "saturation_ratio": 0.35},
        "orbital_compute": {"clearing_price_usd": 241.0, "saturation_ratio": 2.4}}}})
    db.record_market(1, "listings", {"tick": 101, "listings": [
        {"id": "lst-1", "company_id": US, "service_kind": "software_license", "unit_price": 25000.0},
        {"id": "lst-2", "company_id": "co-x", "service_kind": "software_license", "unit_price": 9000.0}]})
    rfps = [{"id": "wave_1", "payout": 500000.0, "kind": "comms_coverage", "release_tick": 50, "bid_deadline_tick": 400,
             "deadline_tick": 5000, "bid_count": 0}] if rfp_open else []
    db.record_market(1, "rfps", {"tick": 101, "rfps": rfps, "public_utilities": []})
    return db


def run(tmp_path, cycles=3, **kw):
    db = ledger(tmp_path, **kw)
    org = OrgStore(db)
    clock = [0.0]
    company = Company(org, clock=lambda: clock[0])
    for _ in range(cycles):
        facts = build_facts(db)
        strategist.sync(org, db, int(facts["tick"]))   # as in the app: refresh rules before the cycle
        company.cycle(facts, pulse(org, facts))
        clock[0] += 5
    return db, org, company


def test_ceo_sets_goals_for_every_org_and_vps_report_up(tmp_path):
    _, org, _ = run(tmp_path)
    owners = {g["owner"] for g in org.goals()}
    assert owners == {"ceo", "vp_launch", "vp_orbital", "vp_markets", "cfo", "vp_infra", "vp_ventures"}
    assert all(g["deadline_tick"] for g in org.goals() if g["owner"] != "ceo" or g["kpi"] == "nev")
    goal_msgs = org.messages(types=("goal",))
    assert {m["sender"] for m in goal_msgs} == {"ceo"} and len(goal_msgs) == 6
    assert all(m["recipient"] == "ceo" for m in org.messages(types=("report",)))


def test_decisions_are_scored_and_follow_approval_tiers(tmp_path):
    _, org, company = run(tmp_path, rfp_open=True)
    d = {x["decision_id"]: x for x in org.decisions()}
    kit = d["asset:power_kit_leo"]                      # $230k -> VP + CFO
    assert set(kit["approvers"]) == {"vp_orbital", "cfo"} and kit["status"] == "approved"
    assert kit["memo"]["delta_nev"] > 0 and kit["memo"]["verdict"] == "approve"
    venture = d["venture:transfer_planning"]            # new business -> Investment Committee
    assert {"ceo", "cfo", "vp_ventures"} <= set(venture["approvers"])
    assert "rfp:wave_1" in d
    launch = d["launch:asm-2"]
    assert launch["kind"] == "launch_payload" and set(launch["approvers"]) == {"vp_launch", "cfo"}
    assert launch["status"] == "approved" and launch["memo"]["delta_nev"] > 0
    assert company.stats["service_requests"] >= 3
    # service traffic is typed request/response pairs only
    sr = org.messages(types=("service_request", "service_response"))
    assert sr and all(set(m["body"]) <= {"interface", "args", "result"} for m in sr)
    assert not any("internal_note" in str(m["body"]) for m in sr)   # provider internals never leak


def test_reserve_breach_vetoes_spend_and_alerts_ceo(tmp_path):
    _, org, _ = run(tmp_path, cash=1_100_000)
    kit = {x["decision_id"]: x for x in org.decisions()}["asset:power_kit_leo"]
    assert kit["status"] in ("vetoed", "rejected") and kit["memo"]["verdict"] == "veto_reserve"
    launch = {x["decision_id"]: x for x in org.decisions()}["launch:asm-2"]
    assert launch["status"] in ("vetoed", "rejected") and launch["memo"]["verdict"] == "veto_reserve"


def test_unfuelled_vehicle_raises_need_and_launch_cost_includes_fuel(tmp_path):
    _, org, _ = run(tmp_path, fuel=0.0)
    assert any(i["kind"] == "vehicle_needs_fuel" for st in ("open", "handled") for i in org.attention(status=st))
    launch = {x["decision_id"]: x for x in org.decisions()}["launch:asm-2"]
    assert launch["kind"] == "launch_payload"
    assert launch["cost_usd"] >= k.POWER_KIT2_COST_USD * (1 + k.INSURANCE_PREMIUM) + k.FUEL_LOAD_USD - 1


def test_same_condition_is_not_redecided_every_pulse_and_portal_renders(tmp_path):
    db, org, company = run(tmp_path, cycles=6)
    assert company.stats["proposals"] <= 4               # one proposal per condition, not per pulse
    snap = snapshot(org, build_facts(db), mode="shadow", loop={"pulses": 6})
    page = render_html(snap)
    assert "SHADOW" in page and "power-beaming kit" in page
    assert len(org.tasks()) >= 1


def test_empty_fleet_proposes_the_campaign_and_only_the_owner_incentive_approves_it(tmp_path):
    import pytest

    from ground_segment.org import autonomy

    db, org, company = run(tmp_path)
    facts = {**build_facts(db), "assemblies": [], "flights": {"total": 5, "failed": 0, "last_outcome": "success", "last_tick": 90}}
    item = {"org": "vp_launch", "kind": "no_launch_vehicle", "key": "no_launch_vehicle", "severity": "medium", "summary": "fleet empty"}
    company.facts = facts
    company._vp_launch_no_launch_vehicle(item)
    d = {x["decision_id"]: x for x in org.decisions()}["launch:campaign"]
    assert d["kind"] == "launch_payload" and d["status"] != "approved"
    assert d["votes"]["ceo"] == "no"          # $587,632 is outside the launch org's $400,000 envelope
    assert d["cost_usd"] == pytest.approx(k.LAUNCHER_COST_USD + k.FUEL_LOAD_USD + k.POWER_KIT2_COST_USD * (1 + k.INSURANCE_PREMIUM))
    assert d["memo"]["p_success"] == pytest.approx((6 / 7) * (1 / 7), abs=0.002)       # reached orbit 5/5, alive in orbit 0/5
    assert "incentive_usd" not in d["memo"]

    autonomy.set_incentive(db, 900_000.0, "owner")
    company._vp_launch_no_launch_vehicle(item)
    d = {x["decision_id"]: x for x in org.decisions()}["launch:campaign"]
    assert d["status"] == "approved", (d["votes"], d["memo"])
    assert d["memo"]["incentive_usd"] == 900_000.0 and d["delta_nev"] == pytest.approx(d["memo"]["base_delta_nev"] + 900_000.0)
    assert d["votes"]["ceo"] == "yes"         # the owner incentive widens the envelope

