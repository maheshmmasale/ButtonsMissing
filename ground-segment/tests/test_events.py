"""/events record, /events.csv and the Recent events strip: read-only over the ledger + HITL runs."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from ground_segment.api import create_app
from ground_segment.config import Settings
from ground_segment.control_loop import ControlLoopRuntimeState
from ground_segment.db import GroundStore
from ground_segment.events import query_events
from ground_segment.ingestor import IngestorRuntimeState
from ground_segment.launches import LaunchLog

HTML = {"Accept": "text/html"}


def _settings() -> Settings:
    return Settings(spacerace_api_url="", spacerace_api_token="", spacerace_site_gate="", database_url="", db_path="",
                    host="127.0.0.1", port=8080, control_tick_seconds=0.1, internal_api_key="k",
                    anthropic_api_key="", durable_api_key="")


def _fill(store: GroundStore) -> None:
    pk = [
        (1, 10, "telemetry_pulse", {"cash": 1.0}),
        (2, 11, "action_receipt", {"ok": True, "summary": "bought 415.0 t lox at earth", "created_id": None}),
        (3, 12, "action_receipt", {"ok": False, "summary": "refuel failed: insufficient lox"}),
        (4, 13, "action_receipt", {"ok": True, "created_id": "trn-1",
                                   "summary": "ORBIT ACHIEVED (flt-1): 266.8 x 282.5 km for asm_starter_lifter_1"}),
        (5, 13, "flight_playback", {"id": "flt-1", "assembly_id": "asm_starter_lifter_1", "outcome": "success",
                                    "diagnostic": "Orbit achieved at T+513.5s", "achieved_apoapsis_m": 282_500.0,
                                    "achieved_periapsis_m": 266_800.0}),
        (6, 14, "event", {"category": "impact", "severity": "info",
                          "message": "Conjunction avoided at leo_equatorial: Starter Lifter Mk-I (asm_starter_lifter_1) evaded"}),
        (7, 15, "event", {"category": "subsystem_fault", "severity": "warning", "message": "Bus overtemp Bearer sr-abcdef123456"}),
        (8, 16, "event", {"category": "launch", "severity": "milestone", "message": "First orbit!"}),
        (9, 17, "order_fill", {"id": "trd-1", "node_id": "llo_depot", "commodity": "lox", "price": 1280.0, "quantity": 12.5}),
        (10, 18, "command_queued", {"command_id": "cmd-1", "target_node": "shackleton_rim", "queued_for_pass_tick": 20, "execute_tick": 21}),
        (12, 19, "event", {"category": "impact", "severity": "alert",
                           "message": "KESSLER ORBITAL COLLISION at leo_equatorial: Starter Lifter Mk-I (asm_starter_lifter_1) shattered"}),
        (11, 19, "dm_received", {"sender_id": "co-9", "topic": "lox", "body": "want 40 t? token sr-zzzzzzzzzz"}),
    ]
    for seq, tick, kind, data in pk:
        store.persist_packet(1, {"seq": seq, "tick": tick, "kind": kind, "data": data})


def test_normalised_newest_first_filters_and_redaction(tmp_path: Path) -> None:
    store = GroundStore(db_path=str(tmp_path / "l.db"))
    try:
        _fill(store)
        rows = query_events(store)["events"]
        assert [r["tick"] for r in rows] == sorted((r["tick"] for r in rows), reverse=True)
        assert "telemetry_pulse" not in {r["kind"] for r in rows} and len(rows) == 11
        from ground_segment.events import severity_class
        assert severity_class(next(r for r in rows if "KESSLER" in r["message"])) == "bad"
        everything = repr(rows)
        assert "sr-abcdef123456" not in everything and "sr-zzzzzzzzzz" not in everything
        assert {r["assembly"] for r in rows if r["tick"] in (13, 14)} == {"asm_starter_lifter_1"}
        ms = query_events(store, milestones_only=True)["events"]
        assert {r["kind"] for r in ms} == {"action_receipt", "flight_playback", "event"} and len(ms) == 3
        assert [r["tick"] for r in query_events(store, category="subsystem_fault")["events"]] == [15]
        assert {r["kind"] for r in query_events(store, kinds=("order_fill",))["events"]} == {"order_fill"}
        failed = [r for r in rows if r["severity"] == "failed"]
        assert len(failed) == 1 and failed[0]["tick"] == 12
    finally:
        store.close()


def test_paging_with_before_tick(tmp_path: Path) -> None:
    store = GroundStore(db_path=str(tmp_path / "l.db"))
    try:
        _fill(store)
        page1 = query_events(store, limit=4)
        assert [r["tick"] for r in page1["events"]] == [19, 19, 18, 17] and page1["next_before_tick"] == 17
        page2 = query_events(store, limit=4, before_tick=page1["next_before_tick"])
        assert [r["tick"] for r in page2["events"]] == [16, 15, 14, 13]
    finally:
        store.close()


def test_empty_db_and_malformed_json(tmp_path: Path) -> None:
    store = GroundStore(db_path=str(tmp_path / "e.db"))
    try:
        assert query_events(store)["events"] == []
        store._execute("INSERT INTO stream_packets (stream_epoch, seq, tick, kind, payload_json, received_at) "
                       "VALUES (1, 1, 5, 'event', '{broken', '2026-12-12T20:00:00+00:00')")
        store._execute("INSERT INTO stream_packets (stream_epoch, seq, tick, kind, payload_json, received_at) "
                       "VALUES (1, 2, 6, 'event', '[1,2]', '2026-12-12T20:00:01+00:00')")
        r = query_events(store)
        assert r["events"] == [] and r["malformed_skipped"] == 2
    finally:
        store.close()


def test_pages_csv_strip_and_hitl_rows(tmp_path: Path) -> None:
    fixtures = Path(__file__).parent / "data" / "hitl"
    store = GroundStore(db_path=str(tmp_path / "l.db"))
    try:
        _fill(store)
        log = LaunchLog(str(fixtures), "")
        client = TestClient(create_app(_settings(), store, IngestorRuntimeState(), ControlLoopRuntimeState(), launch_log=log))
        page = client.get("/events").text
        assert "Event record" in page and "ORBIT ACHIEVED" in page and "HITL test-stand run" in page
        assert 'class="sev ok"' in page and 'class="sev warn"' in page and "sr-abcdef123456" not in page
        assert "milestones only" in client.get("/events?milestones=1").text
        data = client.get("/events?format=json&kind=hitl_run").json()
        assert data["events"] and all(e["kind"] == "hitl_run" for e in data["events"])
        csv_text = client.get("/events.csv?category=impact").text
        assert csv_text.splitlines()[0].startswith("tick,utc,kind") and len(csv_text.splitlines()) == 3
        status = client.get("/status").json()["mission_control"]
        assert len(status["recent_events"]) == 8
        assert "RECENT EVENTS" in client.get("/status", headers=HTML).text
        assert "Recent events" in client.get("/status?view=compact", headers=HTML).text
    finally:
        store.close()
