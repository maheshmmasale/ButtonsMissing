from ground_segment.db import GroundStore
from ground_segment.org import charters
from ground_segment.org.pulse import MEMORY_KEY, compute_kpis, pulse
from ground_segment.org.store import OrgStore
from ground_segment.org.world import MATCH_END_TICK, build_facts, view

US = "co-36923"
FACT_KEYS = {
    "tick", "epoch", "ticks_left", "company_id", "cash", "debt", "nev", "rank", "teams", "orbit_achieved", "rud_count",
    "contracts_completed", "dsn_cost", "utility_revenue", "fleet_value", "infrastructure_value", "beamed_rev", "compute_rev",
    "revenue_per_tick", "weather", "assemblies", "flights", "market", "listings", "rfps", "data",
}


def telem(tick, beamed=0.0, compute=0.0, cash=2_500_000.0, weather="clear"):
    return {"tick": tick, "cash": cash, "credit_debt": 250_000.0, "beamed_power_revenue_usd": beamed,
            "orbital_compute_revenue_usd": compute, "home_weather": {"clearance": weather}, "in_transit_count": 0,
            "assemblies": [
                {"assembly_id": "asm-pad", "label": "Booster", "node_id": "earth_pacific_sea_alpha", "in_transit": False,
                 "link_tier": "ground", "health": 1.0, "fuel_t": 800.0, "bus_temp_k": 290, "has_fault": False, "power_ratio": 1},
                {"assembly_id": "asm-sat", "label": "PowerSat", "node_id": "leo_equatorial", "in_transit": False,
                 "link_tier": "relay", "health": 0.6, "fuel_t": 2.0, "bus_temp_k": 280, "has_fault": False, "power_ratio": 1},
            ]}


def score(company, nev, **kw):
    return {"company_id": company, "name": company, "net_economic_value": nev, "cash": 1.0, "earth_orbit_achieved": True,
            "rud_count": 1, "dsn_downlink_cost": 0.0, "contracts_completed": 2, "utility_revenue": 500.0,
            "fleet_value": 3e5, "infrastructure_value": 1e5, **kw}


def populated(tmp_path):
    db = GroundStore(db_path=str(tmp_path / "w.db"))
    db.reset_epoch(1, company_id=US)
    db.persist_packet(1, {"tick": 100, "seq": 1, "kind": "telemetry_pulse", "data": telem(100, beamed=1000.0)})
    db.persist_packet(1, {"tick": 104, "seq": 2, "kind": "telemetry_pulse", "data": telem(104, beamed=1300.0, compute=100.0)})
    db.persist_packet(1, {"tick": 90, "seq": 3, "kind": "flight_playback",
                          "data": {"id": "f1", "tick": 90, "assembly_id": "asm-pad", "outcome": "orbit_achieved"}})
    db.persist_packet(1, {"tick": 95, "seq": 4, "kind": "flight_playback",
                          "data": {"id": "f2", "tick": 95, "assembly_id": "asm-pad", "outcome": "rud"}})
    db.record_market(1, "macro", {"tick": 104, "macro_economy": {"sectors": {
        "orbital_compute": {"clearing_price_usd": 40.0, "saturation_ratio": 0.3},
        "beamed_power": {"clearing_price_usd": 55.0, "saturation_ratio": 0.7}}}})
    db.record_market(1, "rfps", {"tick": 104, "public_utilities": [], "rfps": [
        {"id": "rfp-open", "payout": 400_000, "kind": "sustained_power", "release_tick": 50, "bid_deadline_tick": 200, "deadline_tick": 900, "bid_count": 1},
        {"id": "rfp-closed", "payout": 1, "kind": "comms_coverage", "release_tick": 10, "bid_deadline_tick": 100, "deadline_tick": 300, "bid_count": 0},
        {"id": "rfp-future", "payout": 1, "kind": "comms_coverage", "release_tick": 500, "bid_deadline_tick": 600, "deadline_tick": 900, "bid_count": 0}]})
    db.record_market(1, "listings", {"tick": 104, "listings": [
        {"id": "l1", "company_id": US, "service_kind": "software_license", "unit_price": 9000},
        {"id": "l2", "company_id": "co-1", "service_kind": "software_license", "unit_price": 11000},
        {"id": "l3", "company_id": "co-2", "service_kind": "launch_rideshare", "unit_price": 70000}]})
    db.record_market(1, "leaderboard", {"tick": 104, "leaderboard": [
        {"rank": 1, "score": score("co-1", 9e6)}, {"rank": 2, "score": score(US, 5e6)}, {"rank": 3, "score": score("co-2", 1e6)}]})
    return db


def base_facts(**over):
    """Hand-built quiet facts: nothing should be raised except what a test switches on."""
    facts = {
        "tick": 1000, "epoch": 1, "ticks_left": MATCH_END_TICK - 1000, "company_id": US, "cash": 2_000_000.0, "debt": 0.0,
        "nev": 5e6, "rank": 4, "teams": 20, "orbit_achieved": True, "rud_count": 0, "contracts_completed": 0, "dsn_cost": 0.0,
        "utility_revenue": 0.0, "fleet_value": 0.0, "infrastructure_value": 0.0, "beamed_rev": 10.0, "compute_rev": 0.0,
        "revenue_per_tick": 5.0, "weather": "scrub",
        "assemblies": [{"assembly_id": "asm-sat", "label": "PowerSat", "node_id": "leo_equatorial", "in_transit": False,
                        "health": 1.0, "fuel_t": 1.0, "has_fault": False, "off_earth": True}],
        "flights": {"total": 1, "failed": 0, "last_outcome": "success", "last_tick": 900},
        "market": {}, "listings": {"total": 1, "ours": [{"id": "l1", "kind": "software_license", "price": 9000}], "software_median": 9000},
        "rfps": {"total": 0, "open": []}, "data": {"last_packet_age_s": 1.0, "fresh": True, "gaps": 0},
    }
    return {**facts, **over}


def make_org(tmp_path):
    return OrgStore(GroundStore(db_path=str(tmp_path / "o.db")))


def keys(items):
    return {i["key"] for i in items}


def test_build_facts_empty_ledger(tmp_path):
    facts = build_facts(GroundStore(db_path=str(tmp_path / "e.db")))
    assert set(facts) == FACT_KEYS
    assert facts["tick"] is None and facts["cash"] is None and facts["rank"] is None and facts["revenue_per_tick"] is None
    assert facts["assemblies"] == [] and facts["market"] == {} and facts["company_id"] == US
    assert facts["flights"] == {"total": 0, "failed": 0, "last_outcome": None, "last_tick": None}
    assert facts["listings"] == {"total": 0, "ours": [], "software_median": None} and facts["rfps"] == {"total": 0, "open": []}
    assert facts["data"]["fresh"] is False and facts["data"]["last_packet_age_s"] is None
    assert set(build_facts(None)) == FACT_KEYS   # a broken ledger still yields every key
    assert set(compute_kpis(facts)) == set(charters.agents())


def test_build_facts_populated_ledger(tmp_path):
    facts = build_facts(populated(tmp_path))
    assert set(facts) == FACT_KEYS
    assert (facts["tick"], facts["epoch"], facts["ticks_left"]) == (104, 1, MATCH_END_TICK - 104)
    assert (facts["cash"], facts["debt"], facts["weather"]) == (2_500_000.0, 250_000.0, "clear")
    assert (facts["rank"], facts["teams"], facts["nev"], facts["orbit_achieved"]) == (2, 3, 5e6, True)
    assert (facts["rud_count"], facts["contracts_completed"], facts["dsn_cost"], facts["utility_revenue"]) == (1, 2, 0.0, 500.0)
    assert (facts["beamed_rev"], facts["compute_rev"]) == (1300.0, 100.0)
    assert facts["revenue_per_tick"] == 100.0   # (1400 - 1000) / (104 - 100)
    assert [(a["assembly_id"], a["off_earth"]) for a in facts["assemblies"]] == [("asm-pad", False), ("asm-sat", True)]
    assert facts["flights"] == {"total": 2, "failed": 1, "last_outcome": "rud", "last_tick": 95}
    assert facts["market"]["beamed_power"] == {"price": 55.0, "saturation": 0.7}
    assert facts["listings"] == {"total": 3, "ours": [{"id": "l1", "kind": "software_license", "price": 9000}], "software_median": 10000}
    assert facts["rfps"]["total"] == 3
    assert facts["rfps"]["open"] == [{"id": "rfp-open", "payout": 400_000, "kind": "sustained_power", "bid_deadline_tick": 200}]
    assert facts["data"]["fresh"] is True and facts["data"]["last_packet_age_s"] < 30 and facts["data"]["gaps"] == 0


def test_view_is_need_to_know(tmp_path):
    facts = build_facts(populated(tmp_path))
    views = {a: view(a, facts) for a in charters.agents()}
    for v in views.values():
        assert v["company"] == {"tick": 104, "ticks_left": MATCH_END_TICK - 104, "nev": 5e6, "rank": 2, "teams": 3, "orbit_achieved": True}

    markets = views["vp_markets"]
    assert not {"assemblies", "flights", "cash", "debt", "cash_total", "data"} & set(markets)
    assert markets["rfps"]["open"][0]["id"] == "rfp-open" and markets["listings"]["ours"] and markets["market"]

    launch = views["vp_launch"]
    assert not {"listings", "rfps", "market", "prices", "cash", "debt", "cash_total", "data"} & set(launch)
    assert len(launch["assemblies"]) == 2 and launch["flights"]["total"] == 2

    assert [a["assembly_id"] for a in views["vp_orbital"]["assemblies"]] == ["asm-sat"] and "flights" not in views["vp_orbital"]
    assert views["vp_infra"]["assemblies"] == [{"assembly_id": "asm-pad", "health_band": "ok"},
                                               {"assembly_id": "asm-sat", "health_band": "degraded"}]
    assert views["vp_infra"]["data"]["fresh"] is True and views["vp_infra"]["costs"] == {"dsn_cost": 0.0}
    assert (views["cfo"]["cash"], views["cfo"]["debt"]) == (2_500_000.0, 250_000.0)
    assert views["cfo"]["prices"] == {"orbital_compute": 40.0, "beamed_power": 55.0} and "listings" not in views["cfo"]
    assert views["ceo"]["cash_total"] == 2_500_000.0 and not {"cash", "debt", "data", "assemblies"} & set(views["ceo"])
    assert "market" in views["vp_ventures"] and "assemblies" not in views["vp_ventures"]
    assert view("intern", facts) == {"company": views["ceo"]["company"]}


def test_compute_kpis(tmp_path):
    kpis = compute_kpis(build_facts(populated(tmp_path)))
    assert set(kpis) == set(charters.agents())
    assert kpis["ceo"] == {"nev": 5e6, "rank": 2, "ticks_left": MATCH_END_TICK - 104}
    assert kpis["vp_launch"] == {"launch_success_rate": 0.5, "vehicles_ready": 1, "rud_count": 1}
    assert kpis["vp_orbital"] == {"assets_in_orbit": 1, "min_health": 0.6, "revenue_per_tick": 100.0}
    assert kpis["vp_markets"] == {"our_listings": 1, "open_rfps": 1, "contracts_completed": 2, "utility_revenue": 500.0}
    assert kpis["cfo"] == {"cash": 2_500_000.0, "debt": 250_000.0, "reserve_ok": True}
    assert kpis["vp_infra"] == {"data_fresh": True, "gaps": 0, "dsn_cost": 0.0}
    assert kpis["vp_ventures"] == {"open_rfps": 1, "compute_saturation": 0.3, "power_saturation": 0.7}
    assert compute_kpis(base_facts(flights={"total": 0, "failed": 0}))["vp_launch"]["launch_success_rate"] is None


def test_pulse_on_real_facts(tmp_path):
    db = populated(tmp_path)
    org, facts = OrgStore(db), build_facts(db)
    first = pulse(org, facts)
    assert keys(first) == {"flight_failed", "asset_unhealthy:asm-sat", "rfp_open:rfp-open"}
    assert all(i["severity"] == "high" and i["kind"] == i["key"] for i in first)
    assert {i["org"] for i in first} == {"vp_launch", "vp_orbital", "vp_markets"}
    second = pulse(org, facts)   # the vehicle was already fuelled on the pad last pulse, weather is clear
    assert keys(second) == {"vehicle_idle_on_pad"} and second[0]["severity"] == "medium"
    assert pulse(org, facts) == []


def test_pulse_dedupes_and_clears(tmp_path):
    org = make_org(tmp_path)
    assert pulse(org, base_facts()) == []
    low_cash = base_facts(cash=400_000.0)
    raised = pulse(org, low_cash)
    assert raised == [{"key": "reserve_breach", "org": "cfo", "severity": "high", "kind": "reserve_breach",
                       "summary": "Cash $400,000 is below the $1,000,000 reserve"}]
    assert pulse(org, low_cash) == [] and len(org.attention("cfo")) == 1   # same condition: raised once
    assert pulse(org, base_facts()) == [] and org.attention("cfo") == []   # cleared -> handled
    assert keys(pulse(org, low_cash)) == {"reserve_breach"}                # comes back -> raised again


def test_pulse_rules(tmp_path):
    org = make_org(tmp_path)
    org.raise_attention("manual", "ceo", "low", "human_note", "not ours to clear", 1)
    assert pulse(org, base_facts()) == []

    stale = base_facts(data={"last_packet_age_s": 90.0, "fresh": False, "gaps": 1}, dsn_cost=500.0, debt=1000.0,
                       ticks_left=200, revenue_per_tick=0, rank=7, assemblies=[],
                       listings={"total": 0, "ours": [], "software_median": None})
    got = {i["key"]: i for i in pulse(org, stale)}
    assert set(got) == {"stream_stale", "dsn_spend", "repay_debt", "no_revenue_asset", "no_listings", "no_revenue_line", "rank_drop",
                        "no_launch_vehicle"}
    assert got["dsn_spend"]["org"] == "vp_infra" and got["dsn_spend"]["severity"] == "high"
    assert (got["rank_drop"]["org"], got["rank_drop"]["severity"], got["no_listings"]["severity"]) == ("ceo", "medium", "low")
    assert [i["severity"] for i in got.values()] == sorted((i["severity"] for i in got.values()), key=["high", "medium", "low"].index)

    assert pulse(org, base_facts(dsn_cost=500.0)) == []   # no further spend: the event stays open for a while...
    assert {i["item_id"] for i in org.attention()} == {"manual", "dsn_spend"}
    assert pulse(org, base_facts(dsn_cost=500.0, tick=1030)) == []   # ...then clears; foreign items are left alone
    assert {i["item_id"] for i in org.attention()} == {"manual"}

    org.set_goal("vp_launch", "ceo", "Reach orbit", "launch_success_rate", 0.95, 900, deadline_tick=1040)
    org.add_task("vp_orbital", "fdir", "Fix sat", 900, due_tick=1040, task_id="t1")
    org.add_task("vp_orbital", "ic", "Follow up", 900, due_tick=1040, task_id="att:task_overdue:t0")
    assert pulse(org, base_facts(tick=1040)) == []
    late = {i["key"]: i for i in pulse(org, base_facts(tick=1041))}
    assert set(late) == {"goal_overdue:vp_launch:launch_success_rate", "task_overdue:t1"}
    assert late["goal_overdue:vp_launch:launch_success_rate"]["org"] == "vp_launch"
    assert (late["task_overdue:t1"]["org"], late["task_overdue:t1"]["severity"]) == ("vp_orbital", "low")
    org.update_task("t1", "done")
    org.close_goal("vp_launch:launch_success_rate")
    assert pulse(org, base_facts(tick=1042)) == [] and {i["item_id"] for i in org.attention()} == {"manual"}


def test_pulse_reports_are_rate_limited(tmp_path):
    org = make_org(tmp_path)
    count = lambda: org.db._fetchone("SELECT COUNT(*) AS n FROM org_reports")["n"]  # noqa: E731
    pulse(org, base_facts(cash=400_000.0, revenue_per_tick=None))
    assert count() == 7
    reports = org.latest_reports()
    assert (reports["cfo"]["status"], reports["vp_ventures"]["status"], reports["ceo"]["status"]) == ("red", "amber", "green")
    assert reports["cfo"]["top_risk"].startswith("Cash $400,000") and reports["ceo"]["top_risk"] == ""
    assert reports["cfo"]["kpis"] == {"cash": 400_000.0, "debt": 0.0, "reserve_ok": False}
    pulse(org, base_facts(tick=1010))
    pulse(org, base_facts(tick=1023))
    assert count() == 7                                   # under 24 ticks since the last report
    pulse(org, base_facts(tick=1024))
    assert count() == 14 and org.latest_reports()["cfo"]["status"] == "green"
    assert org.db.get_cache(MEMORY_KEY)["data"]["last_report"]["cfo"] == 1024


def test_pulse_flags_an_empty_fleet(tmp_path):
    org = make_org(tmp_path)
    raised = pulse(org, base_facts(assemblies=[]))
    assert "no_launch_vehicle" in keys(raised)
    assert "no_launch_vehicle" not in keys(pulse(make_org(tmp_path / "b"), base_facts(assemblies=[], flights={"total": 0, "failed": 0})))

