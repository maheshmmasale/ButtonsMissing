"""Tests for the judge-facing /status mission-control page (issue #9), against a fake local ledger."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from ground_segment.api import create_app
from ground_segment.config import Settings
from ground_segment.control_loop import ControlLoopRuntimeState
from ground_segment.db import GroundStore
from ground_segment.fake_ledger import fill_fake_ledger
from ground_segment.ingestor import IngestorRuntimeState
from ground_segment.status import redact

HTML = {"Accept": "text/html"}


def _client(tmp_path: Path, fill: bool = True) -> tuple[TestClient, GroundStore]:
    store = GroundStore(db_path=str(tmp_path / "ledger.db"))
    if fill:
        fill_fake_ledger(store)
    settings = Settings(
        spacerace_api_url="https://sim.example.com", spacerace_api_token="sr-supersecrettoken", spacerace_site_gate="gate-secret",
        database_url="", db_path="", host="127.0.0.1", port=8080, control_tick_seconds=0.1,
        internal_api_key="internal-secret", anthropic_api_key="sk-ant-secretsecret", durable_api_key="dur-secret",
    )
    ing = IngestorRuntimeState(mode="streaming", ws_connected=True)
    app = create_app(settings, store, ing, ControlLoopRuntimeState(active=True))
    return TestClient(app), store


def test_json_status_unchanged_and_has_mission_control(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    try:
        body = client.get("/status").json()
        assert body["healthy"] is True and body["last_tick"] == 240
        assert body["mission_control"]["health"]["ticks_recorded"] == 240
    finally:
        store.close()


def test_html_for_browsers_and_no_secrets(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    try:
        r = client.get("/status", headers=HTML)
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
        assert 'http-equiv="refresh"' in r.text and "Mission Control" in r.text
        everything = r.text + client.get("/status").text
        for secret in ("sr-supersecrettoken", "gate-secret", "internal-secret", "sk-ant-secretsecret", "dur-secret", "sr-abcdef123456"):
            assert secret not in everything
    finally:
        store.close()


def test_milestones_are_telemetry_proven_with_timestamps(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    try:
        ladder = {m["key"]: m for m in client.get("/status").json()["mission_control"]["milestones"]}
        assert all(m["done"] for m in ladder.values())
        assert ladder["first_launch"]["tick"] == 40 and ladder["first_launch"]["evidence"] == "flight flt_0001"
        assert ladder["first_revenue"]["tick"] == 151 and ladder["first_revenue"]["at"]
        assert ladder["off_earth_asset"]["tick"] == 80  # first tick the asset is off Earth and not in transit
    finally:
        store.close()


def test_unknown_values_render_na_not_invented(tmp_path: Path) -> None:
    client, store = _client(tmp_path, fill=False)
    try:
        s = client.get("/status").json()["mission_control"]
        assert s["economy"]["nev_usd"] is None and s["economy"]["assets_usd"] is None
        assert s["credits"]["left_usd"] is None
        assert not any(m["done"] for m in s["milestones"])
        page = client.get("/status", headers=HTML).text
        assert "n/a" in page and "NO LINK" in page
    finally:
        store.close()


def test_nev_and_credits_come_from_ledger(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    try:
        s = client.get("/status").json()["mission_control"]
        assert s["economy"]["nev_usd"] == 4_000_000.0 and s["economy"]["nev_source"].startswith("whoami")
        assert s["economy"]["cash_minus_debt_usd"] == s["economy"]["cash_usd"] - 250_000.0
        assert abs(s["credits"]["left_usd"] - 437.65) < 1e-6
        d = s["swarm"]["directive_counts"]
        assert d.get("FAILED") == 1 and s["swarm"]["recoveries"]["boosters_recovered"] == 1
    finally:
        store.close()


def test_redact() -> None:
    assert "sr-abcdef123456" not in redact("x Bearer sr-abcdef123456 y")
    assert len(redact("a" * 500, limit=10)) == 10


def test_orbit_uses_server_verdict_then_145km_fallback(tmp_path: Path) -> None:
    store = GroundStore(db_path=str(tmp_path / "o.db"))
    try:
        def flight(seq: int, fid: str, outcome: str, peri: float) -> None:
            store.persist_packet(1, {"seq": seq, "tick": seq, "kind": "flight_playback", "data": {
                "id": fid, "assembly_id": "a", "outcome": outcome, "achieved_apoapsis_m": 300_000.0, "achieved_periapsis_m": peri}})

        from ground_segment.status import _flight_evidence

        flight(1, "f_crash", "crash", 200_000.0)      # server says no, despite a high periapsis
        assert "earth_orbit" not in _flight_evidence(store)
        flight(2, "f_lowperi", "", 144_999.0)         # no verdict: fallback threshold is >= 145 km
        assert "earth_orbit" not in _flight_evidence(store)
        flight(3, "f_edge", "", 145_000.0)
        assert _flight_evidence(store)["earth_orbit"].source == "flight f_edge"
        flight(4, "f_ok", "orbit", 10.0)              # server verdict wins over periapsis
        assert _flight_evidence(store)["earth_orbit"].source == "flight f_edge"  # earliest proof kept
    finally:
        store.close()


def test_link_follows_ledger_freshness_not_in_process_ws_flag(tmp_path: Path) -> None:
    """The page may run in a separate process from the ingestor, so its own ws flag is always False."""
    from datetime import datetime, timedelta, timezone

    from ground_segment.status import StatusTracker, build_snapshot, render_html

    store = GroundStore(db_path=str(tmp_path / "l.db"))
    try:
        store.persist_packet(1, {"seq": 1, "tick": 1, "kind": "telemetry_pulse", "data": {"cash": 10.0, "home_weather": {"clearance": "scrub"}}})
        store.persist_packet(1, {"seq": 2, "tick": 2, "kind": "telemetry_pulse", "data": {"cash": 8.0, "home_weather": {"clearance": "clear"}}})
        detached = IngestorRuntimeState()  # ws_connected=False, like run_status.py
        snap = build_snapshot(store, StatusTracker(), detached, ControlLoopRuntimeState())
        assert snap["health"]["link_live"] is True
        assert [h["wx"] for h in snap["history"]] == ["scrub", "clear"]
        page = render_html(snap)
        assert ">LIVE<" in page and "<svg" in page and "READ-ONLY" in page
        later = datetime.now(timezone.utc) + timedelta(minutes=5)
        assert build_snapshot(store, StatusTracker(), detached, ControlLoopRuntimeState(), now=later)["health"]["link_live"] is False
    finally:
        store.close()


def test_floor_view_is_default_and_toggles_to_compact(tmp_path: Path) -> None:
    client, store = _client(tmp_path)
    try:
        floor = client.get("/status", headers=HTML).text
        assert "BUTTONSMISSING · MISSION CONTROL" in floor and 'href="?view=compact"' in floor
        compact = client.get("/status?view=compact", headers=HTML).text
        assert "ButtonsMissing Mission Control<small>" in compact and 'href="?view=floor"' in compact
        assert 'http-equiv="refresh"' in compact
        assert client.get("/status?view=compact").json()["healthy"] is True  # JSON ignores view
    finally:
        store.close()
