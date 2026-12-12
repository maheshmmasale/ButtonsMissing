"""Tests for the /ranks leaderboard page (public $0 GET /v1/leaderboard, throttled)."""

from __future__ import annotations

from pathlib import Path

from astrokit import wire
from fastapi.testclient import TestClient

from ground_segment.api import create_app
from ground_segment.config import Settings
from ground_segment.control_loop import ControlLoopRuntimeState
from ground_segment.db import GroundStore
from ground_segment.ingestor import IngestorRuntimeState
from ground_segment.ranks import FETCH_MIN_INTERVAL_S, LEADERBOARD_PATH, START_NEV_USD, Leaderboard


def _board(tick: int, our_rank: int = 3) -> dict:
    names = ["Alpha", "Bravo", "Charlie", "Delta"]
    nevs = [9_000_000.0, 4_300_000.0, 4_000_000.0, -35_000.0]
    rows = []
    for i, (n, v) in enumerate(zip(names, nevs), start=1):
        rows.append({"rank": i, "score": {"company_id": "co-us" if i == our_rank else f"co-{i}", "name": "ButtonsMissing" if i == our_rank else n,
                                          "net_economic_value": v, "earth_orbit_achieved": i in (1, 4), "booster_recovered_count": i == 4,
                                          "rud_count": 0, "cash": 0.0}})
    return {"tick": tick, "leaderboard": rows}


class FakeFetch:
    def __init__(self, boards):
        self.boards, self.urls = list(boards), []

    def __call__(self, url):
        self.urls.append(url)
        b = self.boards.pop(0)
        if isinstance(b, Exception):
            raise b
        return b


def test_fetch_is_public_unmetered_and_throttled(tmp_path: Path) -> None:
    fetch = FakeFetch([_board(10), _board(11)])
    lb = Leaderboard("https://sim.example.com/", str(tmp_path / "ranks.db"), fetch=fetch)
    lb.refresh(now=1000.0)
    lb.refresh(now=1000.0 + FETCH_MIN_INTERVAL_S - 1)   # throttled
    assert fetch.urls == ["https://sim.example.com" + LEADERBOARD_PATH]
    assert wire.metered_kind(LEADERBOARD_PATH) is None
    lb.refresh(now=1000.0 + FETCH_MIN_INTERVAL_S)
    assert len(fetch.urls) == 2 and lb.board["tick"] == 11


def test_error_keeps_last_good_board_and_history_accumulates(tmp_path: Path) -> None:
    lb = Leaderboard("https://x", str(tmp_path / "ranks.db"), fetch=FakeFetch([_board(10, 3), RuntimeError("boom sr-abcdef123456"), _board(12, 2)]))
    lb.refresh(now=0.0)
    lb.refresh(now=100.0)
    assert lb.board["tick"] == 10 and "boom" in lb.error and "sr-abcdef123456" not in lb.error
    lb.refresh(now=200.0)
    assert lb.error == "" and lb.history("co-us") == [(10, 3, 4_000_000.0), (12, 2, 4_300_000.0)]


def test_ranks_page_renders_and_never_writes_ledger(tmp_path: Path) -> None:
    store = GroundStore(db_path=str(tmp_path / "ledger.db"))
    try:
        store.get_cursor = lambda: {"company_id": "co-us"}
        settings = Settings(spacerace_api_url="https://sim.example.com", spacerace_api_token="", spacerace_site_gate="",
                            database_url="", db_path="", host="127.0.0.1", port=8080, control_tick_seconds=0.1,
                            internal_api_key="k", anthropic_api_key="", durable_api_key="")
        lb = Leaderboard(settings.spacerace_api_url, str(tmp_path / "ranks.db"), fetch=FakeFetch([_board(10)]))
        client = TestClient(create_app(settings, store, IngestorRuntimeState(), ControlLoopRuntimeState(), leaderboard=lb))
        page = client.get("/ranks").text
        assert "Leaderboard" in page and "#3 <small>of 4</small>" in page and "<svg" in page
        assert "reached orbit" in page and 'class="hl"' in page and "Full table" in page
        data = client.get("/ranks?format=json").json()
        assert data["tick"] == 10 and [t["us"] for t in data["teams"]] == [False, False, True, False]
        assert abs(data["teams"][2]["delta"] - (4_000_000.0 - START_NEV_USD)) < 1e-6
        assert store._fetchone("SELECT name FROM sqlite_master WHERE name = 'board_rows'") is None  # history lives in ranks.db
    finally:
        store.close()


def test_empty_board_renders(tmp_path: Path) -> None:
    from ground_segment.ranks import build_ranks, render_ranks_html

    lb = Leaderboard("", "", fetch=FakeFetch([]))
    lb.refresh()
    assert "No leaderboard yet" in render_ranks_html(build_ranks(lb, "co-us"))


def _app_with_board(tmp_path: Path, board: dict):
    from ground_segment.launches import LaunchLog

    store = GroundStore(db_path=str(tmp_path / "l.db"))
    store.set_cache("whoami", {"net_economic_value": 4_159_271.12})        # match start, stale by design
    store.update_hello_metadata("co-us", "earth_x", 5)
    for seq, fid in enumerate(("f1", "f2"), start=1):
        store.persist_packet(1, {"seq": seq, "tick": seq, "kind": "flight_playback", "data": {
            "id": fid, "assembly_id": "a", "outcome": "orbit", "achieved_apoapsis_m": 3e5, "achieved_periapsis_m": 2.8e5}})
    lb = Leaderboard("https://sim.example.com", str(tmp_path / "ranks.db"), fetch=FakeFetch([board]))
    settings = Settings(spacerace_api_url="https://sim.example.com", spacerace_api_token="", spacerace_site_gate="", database_url="",
                        db_path=str(tmp_path / "l.db"), host="127.0.0.1", port=8080, control_tick_seconds=0.1,
                        internal_api_key="", anthropic_api_key="", durable_api_key="")
    app = create_app(settings, store, IngestorRuntimeState(), ControlLoopRuntimeState(), leaderboard=lb,
                     launch_log=LaunchLog(str(tmp_path / "none"), ""))
    return TestClient(app), store


def test_status_nev_comes_from_the_leaderboard_not_whoami_start(tmp_path: Path) -> None:
    board = _board(77)
    us = next(r for r in board["leaderboard"] if r["score"]["company_id"] == "co-us")
    us["score"].update(net_economic_value=3_686_344.0, fleet_value=1000.0, infrastructure_value=500.0)
    client, store = _app_with_board(tmp_path, board)
    try:
        eco = client.get("/status").json()["mission_control"]["economy"]
        assert eco["nev_usd"] == 3_686_344.0 and eco["nev_source"] == "leaderboard, tick 77"
        assert eco["assets_usd"] == 1500.0
    finally:
        store.close()


def test_status_falls_back_to_whoami_when_board_unavailable(tmp_path: Path) -> None:
    client, store = _app_with_board(tmp_path, {"tick": 1, "leaderboard": []})
    try:
        eco = client.get("/status").json()["mission_control"]["economy"]
        assert eco["nev_usd"] == 4_159_271.12 and eco["nev_source"].startswith("whoami") and eco["assets_usd"] is None
    finally:
        store.close()


def test_ranks_page_shows_our_launches(tmp_path: Path) -> None:
    client, store = _app_with_board(tmp_path, _board(9))
    try:
        page = client.get("/ranks", headers={"Accept": "text/html"}).text
        assert "Our launches" in page and "2 <small>live</small>" in page
        assert client.get("/ranks?format=json").status_code == 200
    finally:
        store.close()
