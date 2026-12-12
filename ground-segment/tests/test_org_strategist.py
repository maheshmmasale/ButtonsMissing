"""Strategist: rules from recorded failures (event shapes copied from the live stream)."""

from __future__ import annotations

from ground_segment.db import GroundStore
from ground_segment.org import strategist
from ground_segment.org.store import OrgStore

EVENTS = [
    (1766, "alert", "impact", "KESSLER ORBITAL COLLISION at leo_equatorial: uncontrolled Starter Lifter Mk-I (asm_starter_lifter_1) shattered at 10.1 km/s (602 GJ)"),
    (4384, "alert", "thermal_runaway", "CATASTROPHIC THERMAL RUNAWAY: bm-freeflyer-3 (asm-42378) at leo_freeflyer reached 403.6K (> 395K) — avionics fried!"),
    (4401, "alert", "thermal_runaway", "CATASTROPHIC THERMAL RUNAWAY: bm-freeflyer-4 (asm-42485) at leo_freeflyer reached 408.6K (> 395K) — avionics fried!"),
    (4622, "info", "impact", "Conjunction avoided at leo_equatorial: bm-compute-125-1 (asm-42903) evaded 9.3 km/s pass (attitude dodge executed, 0% damage)"),
    (4633, "alert", "impact", "KESSLER ORBITAL COLLISION at leo_equatorial: uncontrolled bm-compute-125-1 (asm-42903) shattered at 11.1 km/s (617 GJ)"),
    (4500, "warning", "subsystem_fault", "TELEMETRY ANOMALY [thermal_bus] on bm-compute-125-1 (asm-42903) at leo_equatorial: bus hot"),
    (4501, "warning", "subsystem_fault", "TELEMETRY ANOMALY [cryo_ullage] on Starter (asm_starter_lifter_1) at leo_equatorial: ullage"),
    (4502, "warning", "subsystem_fault", "TELEMETRY ANOMALY [cryo_ullage] on Starter (asm_starter_lifter_1) at leo_equatorial: ullage"),
    (4503, "warning", "subsystem_fault", "TELEMETRY ANOMALY [cryo_ullage] on Starter (asm_starter_lifter_1) at leo_equatorial: ullage"),
]


def make(tmp_path, events=EVENTS, flights=(("success", 4536),)):
    db = GroundStore(db_path=str(tmp_path / "s.db"))
    db.reset_epoch(1)
    seq = 1
    for tick, sev, cat, msg in events:
        db.persist_packet(1, {"tick": tick, "seq": seq, "kind": "event", "data": {"tick": tick, "severity": sev, "category": cat, "message": msg}})
        seq += 1
    for outcome, tick in flights:
        db.persist_packet(1, {"tick": tick, "seq": seq, "kind": "flight_playback", "data": {"id": f"f{seq}", "tick": tick, "assembly_id": "asm-1",
                                                                                         "phase": "ascent", "outcome": outcome}})
        seq += 1
    return db, OrgStore(db)


def test_findings_separate_orbit_losses_from_flights(tmp_path):
    db, _ = make(tmp_path)
    f = strategist.analyze(db, 4700)
    assert len(f["losses"]) == 4 and len(f["recent_losses"]) == 3
    assert {x["cause"] for x in f["losses"]} == {"debris_collision", "thermal_runaway"}
    assert f["warnings"]["cryo_ullage"]["count"] == 3 and f["avoided_by_node"] == {"leo_equatorial": 1}
    assert f["summary"].startswith("1 of 1 flights reached orbit") and "4 assets lost in orbit" in f["summary"]


def test_rules_are_derived_stored_and_block(tmp_path):
    db, org = make(tmp_path)
    out = strategist.sync(org, db, 4700)
    ids = {r["rule_id"] for r in strategist.rules(org, 4700)}
    assert {"freeze_after_losses", "avoid_node:leo_equatorial", "thermal_margin", "survival_program_first", "cryo_management"} <= ids
    assert out["rules"] == len(ids)
    v = strategist.violations(org, 4700, "launch_payload", "leo_equatorial")
    assert any(x.startswith("freeze_after_losses") for x in v) and any(x.startswith("avoid_node:leo_equatorial") for x in v)
    assert strategist.violations(org, 4700, "rfp_bid") == []              # rules only bind the kinds they name
    assert any("[BLOCKING]" in line for line in strategist.for_context(org, 4700, "vp_launch"))
    assert strategist.for_context(org, 4700, "vp_markets") == []           # need-to-know: not addressed to Markets


def test_board_waiver_and_expiry(tmp_path):
    db, org = make(tmp_path)
    strategist.sync(org, db, 4700)
    assert strategist.waive(org, "freeze_after_losses", "Mahesh", 4700, for_ticks=100)
    assert not strategist.waive(org, "freeze_after_losses", " ", 4700) and not strategist.waive(org, "nope", "x", 4700)
    v = strategist.violations(org, 4750, "launch_payload", "sso_polar")
    assert v == []                                                          # freeze waived, other node not blocked
    assert strategist.violations(org, 4750, "launch_payload", "leo_equatorial")   # node rule still stands
    assert strategist.violations(org, 4801, "launch_payload", "sso_polar")        # waiver expired
    strategist.sync(org, db, 4750)
    assert any(r["waived"] for r in strategist.rules(org, 4750))             # sync keeps the waiver


def test_rules_retire_when_losses_age_out_and_failed_flight_grounds(tmp_path):
    db, org = make(tmp_path, flights=(("success", 4000), ("rud", 4690)))
    strategist.sync(org, db, 4700)
    assert strategist.violations(org, 4700, "launch", None)
    assert any(r["rule_id"] == "ground_after_failed_flight" for r in strategist.rules(org, 4700))
    strategist.sync(org, db, 9000)                                          # everything is older than the window
    ids = {r["rule_id"] for r in strategist.rules(org, 9000)}
    assert "freeze_after_losses" not in ids and "ground_after_failed_flight" not in ids and "avoid_node:leo_equatorial" not in ids
    assert "thermal_margin" in ids                                           # design lessons stay


def test_no_failures_no_rules(tmp_path):
    db, org = make(tmp_path, events=[], flights=(("success", 10),))
    assert strategist.sync(org, db, 100)["rules"] == 0 and strategist.violations(org, 100, "launch_payload", "leo_equatorial") == []


def test_unknown_failure_type_makes_a_blocking_rule(tmp_path):
    ev = [(4600, "alert", "reactor_breach", "Containment lost: bm-nuke-1 (asm-7) destroyed at geo_ring")]
    db, org = make(tmp_path, events=ev)
    strategist.sync(org, db, 4700)
    rule = next(r for r in strategist.rules(org, 4700) if r["rule_id"] == "unknown_loss:reactor_breach")
    assert rule["blocking"] and strategist.violations(org, 4700, "launch_payload", "sso_polar")


def test_tripwire_learned_from_precursors_fires_on_a_live_asset(tmp_path):
    ev = [(4500 + i, "warning", "subsystem_fault", f"TELEMETRY ANOMALY [thermal_bus] on dead-1 (asm-dead) at leo_freeflyer: hot") for i in range(3)]
    ev += [(4510, "alert", "thermal_runaway", "CATASTROPHIC THERMAL RUNAWAY: dead-1 (asm-dead) at leo_freeflyer reached 408K")]
    ev += [(4650 + i, "warning", "subsystem_fault", f"TELEMETRY ANOMALY [thermal_bus] on live-1 (asm-live) at sso_polar: hot") for i in range(3)]
    db, org = make(tmp_path, events=ev)
    out = strategist.sync(org, db, 4700)
    trip = next(r for r in strategist.rules(org, 4700) if r["rule_id"] == "tripwire:thermal_bus")
    assert trip["params"]["threshold"] == 3 and not trip["blocking"]
    assert out["tripped"] == [{"assembly_id": "asm-live", "code": "thermal_bus", "count": 3, "threshold": 3}]


def test_fail_closed_when_analysis_is_stale_or_broken(tmp_path):
    db, org = make(tmp_path, events=[])
    strategist.init(org)
    assert any("strategist_stale" in v for v in strategist.violations(org, 100, "launch_payload", "sso_polar"))   # never ran
    strategist.sync(org, db, 100)
    assert strategist.violations(org, 150, "launch_payload", "sso_polar") == []
    assert any("strategist_stale" in v for v in strategist.violations(org, 100 + strategist.STALE_TICKS + 1, "launch", None))
    db.set_cache(strategist.STATE_KEY, {"last_sync_tick": 150, "ok": False})                                     # it crashed
    assert strategist.violations(org, 151, "launch_payload", "sso_polar")
    assert strategist.violations(org, 151, "rfp_bid") == []                                                       # other work continues


def test_board_rules_block_and_survive_sync(tmp_path):
    db, org = make(tmp_path, events=[])
    strategist.sync(org, db, 100)
    rid = strategist.add_board_rule(org, "No launches during judging", "Hold all launches until I say so.", "Mahesh", 100)
    assert rid == "board:no-launches-during-judging" and strategist.violations(org, 101, "launch_payload", "sso_polar")
    strategist.sync(org, db, 120)
    assert strategist.violations(org, 121, "launch_payload", "sso_polar")           # code did not retire it
    strategist.retire_board_rule(org, rid)
    assert strategist.violations(org, 122, "launch_payload", "sso_polar") == []
