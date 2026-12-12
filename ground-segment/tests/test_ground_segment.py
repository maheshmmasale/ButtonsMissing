"""End-to-end unit tests for storage, WebSocket reconnect/backfill state machine, 1s control loop, and HTTP API."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from ground_segment.api import create_app
from ground_segment.client import SpaceRaceClient, StateBudgetExceeded, is_full_state_request
from ground_segment.config import Settings
from ground_segment.control_loop import ControlLoop, ControlLoopRuntimeState
from ground_segment.db import GroundStore
from ground_segment.ingestor import IngestorRuntimeState, StreamIngestor


def _make_settings(
    api_url: str = "https://sim.example.com", token: str = "sr-test-token", internal_key: str = "", dsn_budget_db: str = ""
) -> Settings:
    return Settings(
        spacerace_api_url=api_url,
        spacerace_api_token=token,
        spacerace_site_gate="",
        database_url="",
        db_path="",
        host="127.0.0.1",
        port=8080,
        control_tick_seconds=0.1,
        internal_api_key=internal_key,
        anthropic_api_key="",
        durable_api_key="",
        dsn_budget_db=dsn_budget_db,
    )


def test_sqlite_wal_packet_persistence_and_idempotency(tmp_path: Path) -> None:
    db_file = tmp_path / "test.db"
    store = GroundStore(db_path=str(db_file))
    try:
        # 1. telemetry_pulse
        store.persist_packet(
            1,
            {
                "seq": 10,
                "tick": 100,
                "kind": "telemetry_pulse",
                "data": {
                    "tick": 100,
                    "cash": 3950000.0,
                    "home_spaceport_id": "earth_cape_canaveral",
                    "home_weather": {"clearance": "scrub", "wind_shear_ms": 24.0},
                    "assemblies": [{"assembly_id": "asm_starter_lifter_1", "link_tier": "high_gain_pass"}],
                },
            },
        )
        # Duplicate (epoch=1, seq=10) must be idempotent
        store.persist_packet(
            1,
            {
                "seq": 10,
                "tick": 100,
                "kind": "telemetry_pulse",
                "data": {"tick": 100, "cash": 3950000.0},
            },
        )

        # 2. recon_geoscan + flight_playback + action_receipt + assay_discovery
        store.persist_packet(
            1,
            {
                "seq": 11,
                "tick": 101,
                "kind": "recon_geoscan",
                "data": {
                    "body_id": "moon",
                    "cells": [
                        {
                            "body_id": "moon",
                            "lat_deg": -89.4,
                            "lon_deg": 122.0,
                            "scanned_tick": 100,
                            "noise_sigma": 0.05,
                            "grades": {"water_ice": 0.07},
                            "terrain_slope_deg": 4.2,
                            "boulder_hazard": 0.1,
                            "horizon_sun_mask": 0.9,
                            "co2_atm_available": False,
                        }
                    ],
                },
            },
        )
        store.persist_packet(
            1,
            {
                "seq": 12,
                "tick": 101,
                "kind": "flight_playback",
                "data": {
                    "id": "flt-01",
                    "tick": 101,
                    "assembly_id": "asm_starter_lifter_1",
                    "phase": "ascent",
                    "outcome": "success",
                    "diagnostic": "Orbit achieved",
                    "achieved_apoapsis_m": 210000.0,
                    "achieved_periapsis_m": 185000.0,
                    "booster_recovered": True,
                    "telemetry": [{"t": 0.0, "alt": 0.0}],
                },
            },
        )
        store.persist_packet(
            1,
            {
                "seq": 13,
                "tick": 101,
                "kind": "action_receipt",
                "data": {
                    "ok": True,
                    "summary": "Launched asm_starter_lifter_1",
                    "created_id": "tr-01",
                    "tick": 101,
                },
            },
        )
        store.persist_packet(
            1,
            {
                "seq": 14,
                "tick": 102,
                "kind": "assay_discovery",
                "data": {
                    "node_id": "shackleton_rim",
                    "survey_level": 2,
                    "direct_survey": True,
                    "revealed_deposits": {"water_ice": 0.06},
                    "discovered_quirk": "polar_ridge",
                },
            },
        )

        cursor = store.get_cursor()
        assert cursor["stream_epoch"] == 1
        assert cursor["last_seq"] == 14
        assert cursor["last_tick"] == 102

        counts = store.get_packet_counts()
        assert counts["telemetry_pulse"] == 1
        assert counts["recon_geoscan"] == 1
        assert counts["flight_playback"] == 1
        assert counts["action_receipt"] == 1
        assert counts["assay_discovery"] == 1

        assert len(store.query_geoscans("moon")) == 1
        assert len(store.query_flights(outcome="success")) == 1
        assert store.get_flight_detail("flt-01")["telemetry"] == [{"t": 0.0, "alt": 0.0}]
        assert len(store.query_assays()) == 1
        assert len(store.query_receipts()) == 1
    finally:
        store.close()


def test_ingestor_epoch_reset_and_lag_backfill(tmp_path: Path) -> None:
    store = GroundStore(db_path=str(tmp_path / "ingestor.db"))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/company/state":
            return httpx.Response(200, json={"company_id": "co_01", "tick": 5})
        if request.url.path == "/v1/company/stream":
            after_seq = int(request.url.params.get("after_seq", "0"))
            if after_seq == 0:
                return httpx.Response(
                    200,
                    json={
                        "packets": [
                            {"seq": 1, "tick": 5, "kind": "event", "data": {"message": "boot"}},
                            {"seq": 2, "tick": 6, "kind": "event", "data": {"message": "ready"}},
                        ],
                        "has_more": False,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "packets": [
                        {"seq": 3, "tick": 7, "kind": "event", "data": {"message": "caught_up"}},
                    ],
                    "has_more": False,
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    async def _run() -> None:
        settings = _make_settings(dsn_budget_db=str(tmp_path / "budget.db"))
        mock_http = httpx.AsyncClient(base_url=settings.spacerace_api_url, transport=httpx.MockTransport(handler))
        client = SpaceRaceClient(settings, http_client=mock_http, tick_fn=lambda: store.get_cursor()["last_tick"])
        ingestor = StreamIngestor(settings, store, client)

        # Pretend we were previously at epoch=1, seq=99, then server restarts at epoch=2, latest_seq=2
        store.persist_packet(1, {"seq": 99, "tick": 50, "kind": "event", "data": {}})
        epoch, last_seq = await ingestor.handle_frame(
            {
                "kind": "hello",
                "company_id": "co_01",
                "home_spaceport_id": "earth_kourou",
                "current_tick": 6,
                "stream_epoch": 2,
                "latest_seq": 2,
                "min_available_seq": 1,
            },
            epoch=1,
            last_seq=99,
        )
        assert epoch == 2
        assert last_seq == 2
        assert store.get_cache("cold_recovery_state") is not None

        # Now simulate stream_lagged -> HTTP backfill brings us to seq=3
        epoch, last_seq = await ingestor.handle_frame({"kind": "stream_lagged"}, epoch=epoch, last_seq=last_seq)
        assert last_seq == 3
        await mock_http.aclose()

    try:
        asyncio.run(_run())
        cursor = store.get_cursor()
        assert cursor["stream_epoch"] == 2
        assert cursor["last_seq"] == 3
        assert cursor["company_id"] == "co_01"
    finally:
        store.close()


def _budget_client(tmp_path: Path, calls: list[str], tick: list[int], status: int = 200, name: str = "budget.db") -> tuple[SpaceRaceClient, httpx.AsyncClient]:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path + ("?compact=0" if request.url.params.get("compact") == "0" else ""))
        return httpx.Response(status, json={"tick": tick[0], "cash_usd": 4e6}, headers={"Retry-After": "0"})

    settings = _make_settings(dsn_budget_db=str(tmp_path / name))
    http = httpx.AsyncClient(base_url=settings.spacerace_api_url, transport=httpx.MockTransport(handler))
    return SpaceRaceClient(settings, http_client=http, tick_fn=lambda: tick[0]), http


async def _refused(coro: Any) -> bool:
    try:
        await coro
    except StateBudgetExceeded:
        return True
    return False


def test_metered_pulls_budgeted_per_window_refused_before_sending(tmp_path: Path) -> None:
    assert is_full_state_request("/v1/company/state")
    assert is_full_state_request("/v1/company/telemetry", {"compact": 0})
    assert not is_full_state_request("/v1/company/telemetry")
    assert not is_full_state_request("/v1/company/whoami")
    calls: list[str] = []
    tick = [100]

    async def _run() -> None:
        client, http = _budget_client(tmp_path, calls, tick)
        assert (await client.get_cold_recovery_state())["cash_usd"] == 4e6
        # A polling loop is refused locally: no request goes out, $0 spent.
        for _ in range(5):
            assert await _refused(client.get_cold_recovery_state())
        assert await _refused(client._request_safe("GET", "/v1/company/telemetry", params={"compact": 0}))
        assert calls == ["/v1/company/state"]
        # Compact has its own allowance: 2 per 16 ticks.
        await client._request_safe("GET", "/v1/company/telemetry")
        await client._request_safe("GET", "/v1/company/telemetry", params={"compact": 1})
        assert await _refused(client._request_safe("GET", "/v1/company/telemetry"))
        assert len(calls) == 3
        # Next window: allowance returns.
        tick[0] = 132
        await client.get_cold_recovery_state()
        assert calls.count("/v1/company/state") == 2
        await http.aclose()

    asyncio.run(_run())


def test_budget_survives_restart_and_503_is_not_retried(tmp_path: Path) -> None:
    calls: list[str] = []
    tick = [10]

    async def _run() -> None:
        c1, h1 = _budget_client(tmp_path, calls, tick, status=503)
        try:
            await c1.get_cold_recovery_state()
        except Exception as exc:  # 503 surfaces, no retry
            assert "503" in str(exc)
        assert calls == ["/v1/company/state"]
        await h1.aclose()
        # "Restart": a brand-new client on the same ledger DB must still be refused.
        for _ in range(3):
            c2, h2 = _budget_client(tmp_path, calls, tick)
            assert await _refused(c2.get_cold_recovery_state())
            await h2.aclose()
        assert calls == ["/v1/company/state"]

    asyncio.run(_run())


def test_metered_pull_fails_closed(tmp_path: Path) -> None:
    calls: list[str] = []

    async def _run() -> None:
        # Tick unknown (no stream, no whoami yet).
        client, http = _budget_client(tmp_path, calls, [0])
        assert await _refused(client.get_cold_recovery_state())
        # ...until whoami ($0) reveals the server tick.
        tick = [0]
        client2, http2 = _budget_client(tmp_path, calls, tick, name="b2.db")
        client2.tick_fn = None
        tick[0] = 42
        await client2.get_whoami()
        await client2.get_cold_recovery_state()
        assert calls.count("/v1/company/state") == 1
        # Budget DB unreachable / not configured -> refuse, nothing sent.
        n = len(calls)
        bad = SpaceRaceClient(_make_settings(dsn_budget_db=str(tmp_path / "no" / "dir" / "b.db")), http_client=http, tick_fn=lambda: 9)
        assert await _refused(bad.get_cold_recovery_state())
        unconfigured = SpaceRaceClient(_make_settings(), http_client=http, tick_fn=lambda: 9)
        assert await _refused(unconfigured.get_cold_recovery_state())
        assert len(calls) == n
        await http.aclose()
        await http2.aclose()

    asyncio.run(_run())


def test_two_clients_share_one_budget_concurrently(tmp_path: Path) -> None:
    calls: list[str] = []

    async def _run() -> None:
        pairs = [_budget_client(tmp_path, calls, [300]) for _ in range(6)]
        results = await asyncio.gather(*(c.get_cold_recovery_state() for c, _ in pairs), return_exceptions=True)
        ok = [r for r in results if isinstance(r, dict)]
        assert len(ok) == 1 and len(calls) == 1
        assert all(isinstance(r, StateBudgetExceeded) for r in results if not isinstance(r, dict))
        for _, h in pairs:
            await h.aclose()

    asyncio.run(_run())


def test_client_uses_shared_wire_rules() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json={"packets": [], "has_more": False, "queued": 1})

    async def _run() -> None:
        settings = _make_settings()
        http = httpx.AsyncClient(base_url=settings.spacerace_api_url, transport=httpx.MockTransport(handler))
        client = SpaceRaceClient(settings, http_client=http)
        await client.get_stream_page(after_seq=0)
        assert seen[-1]["limit"] == "1000"  # one backfill page size, shared with astrokit
        n = len(seen)
        for key, acts in (("", [{"kind": "x"}]), ("k", []), ("k" * 65, [{"kind": "x"}]), ("k", [{"kind": "launch_transit"}] * 5)):
            try:
                await client.submit_actions(key, acts)
            except ValueError:
                continue
            raise AssertionError("preflight did not refuse")
        assert len(seen) == n  # refused locally, nothing sent
        await http.aclose()

    asyncio.run(_run())


def test_control_loop_weather_and_pass_holds_plus_api(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SWARM_WRITE_KEY","test-write")
    store = GroundStore(db_path=str(tmp_path / "control.db"))
    submitted_keys: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/company/actions":
            import json

            body = json.loads(request.content.decode())
            submitted_keys.append(body["idempotency_key"])
            return httpx.Response(200, json={"ok": True, "company_id": "co_01", "queued": len(body["actions"]), "deduplicated": False})
        return httpx.Response(404)

    settings = _make_settings(internal_key="team-secret-123")
    ingestor_state = IngestorRuntimeState(mode="streaming", ws_connected=True)
    control_state = ControlLoopRuntimeState(active=True)
    app = create_app(settings, store, ingestor_state, control_state)
    api_client = TestClient(app)

    try:
        # Public /status works without X-Internal-Key
        r_status = api_client.get("/status")
        assert r_status.status_code == 200
        assert r_status.json()["healthy"] is True

        # Protected /directives requires X-Internal-Key
        assert api_client.get("/directives").status_code == 401

        # Enqueue a weather-gated launch directive via HTTP API
        r_post = api_client.post(
            "/directives",
            headers={"X-Internal-Key": "team-secret-123","X-Approver":"test","X-Swarm-Write-Key":"test-write"},
            json={
                "idempotency_key": "m1-launch-leo",
                "mission_id": "m1",
                "step_name": "launch",
                "require_weather": "clear",
                "actions": [
                    {
                        "kind": "launch_transit",
                        "assembly_id": "asm_starter_lifter_1",
                        "destination_node": "leo_return",
                        "launch_azimuth_deg": 45.0,
                    }
                ],
            },
        )
        assert r_post.status_code == 200

        async def _step_control(weather_clearance: str) -> int:
            store.persist_packet(
                1,
                {
                    "seq": 1 if weather_clearance == "scrub" else 2,
                    "tick": 10 if weather_clearance == "scrub" else 11,
                    "kind": "telemetry_pulse",
                    "data": {
                        "tick": 10 if weather_clearance == "scrub" else 11,
                        "cash": 3800000.0,
                        "home_weather": {"clearance": weather_clearance},
                        "assemblies": [],
                    },
                },
            )
            mock_http = httpx.AsyncClient(base_url=settings.spacerace_api_url, transport=httpx.MockTransport(handler))
            sr_client = SpaceRaceClient(settings, http_client=mock_http)
            from types import SimpleNamespace
            sr_client.writer = SimpleNamespace(valid=lambda: True)
            loop = ControlLoop(settings, store, sr_client, control_state)
            count = await loop.step_once()
            await mock_http.aclose()
            return count

        # Tick 10: weather is 'scrub' -> directive must be HELD (0 dispatched)
        assert asyncio.run(_step_control("scrub")) == 0
        assert submitted_keys == []
        assert control_state.held_batches_last_tick == 1

        # Tick 11: weather clears -> directive automatically dispatches!
        assert asyncio.run(_step_control("clear")) == 1
        assert submitted_keys == ["m1-launch-leo"]

        directives = api_client.get("/directives", headers={"X-Internal-Key": "team-secret-123"}).json()["directives"]
        assert directives[0]["status"] == "SUBMITTED"
        assert directives[0]["queued_count"] == 1
    finally:
        store.close()


def test_astrokit_and_ground_segment_share_one_budget_file(tmp_path: Path) -> None:
    from astrokit import wire

    calls: list[str] = []
    ledger = str(tmp_path / "shared.db")
    # astrokit's stdlib client spends the full-state allowance...
    wire.DsnBudget(wire.SqliteDsnBackend(ledger), None, lambda: 200).charge("full")

    async def _run() -> None:
        settings = _make_settings(dsn_budget_db=ledger)

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            return httpx.Response(200, json={})

        http = httpx.AsyncClient(base_url=settings.spacerace_api_url, transport=httpx.MockTransport(handler))
        client = SpaceRaceClient(settings, http_client=http, tick_fn=lambda: 205)
        # ...so the async service is refused in the same window, with nothing sent.
        assert await _refused(client.get_cold_recovery_state())
        assert calls == []
        await http.aclose()

    asyncio.run(_run())


def test_macro_trend_slopes(tmp_path: Path) -> None:
    store = GroundStore(db_path=str(tmp_path / "t.db"))
    try:
        for tick, price, sat in [(0, 100.0, 0.1), (14, 114.0, 0.2), (28, 128.0, 0.3)]:
            store.record_market(
                0, "macro", {"tick": tick, "macro_economy": {"sectors": {"ice": {"clearing_price_usd": price, "saturation_ratio": sat}}}}
            )
        app = create_app(_make_settings(), store, IngestorRuntimeState(), ControlLoopRuntimeState())
        c = TestClient(app)
        ice = c.get("/query/market/macro_trend").json()["sectors"]["ice"]
        assert abs(ice["clearing_price"]["slope_per_tick"] - 1.0) < 1e-9
        assert abs(ice["saturation"]["slope_per_tick"] - 0.1 / 14) < 1e-9
        assert ice["clearing_price"]["latest"] == 128.0
        assert c.get("/public/feed").json()["macro_trend"]["sectors"]["ice"]["saturation"]["latest"] == 0.3
        assert c.get("/status").json()["market_snapshot_counts"] == {"macro": 3}
    finally:
        store.close()


def test_legacy_market_snapshots_table_is_migrated(tmp_path: Path) -> None:
    import sqlite3

    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE market_snapshots (source TEXT, tick INTEGER, captured_at TEXT, payload_json TEXT)"
    )
    conn.execute("INSERT INTO market_snapshots VALUES ('macro', 1, 'x', '{}')")
    conn.commit()
    conn.close()

    store = GroundStore(db_path=str(db))
    try:
        store.record_market(0, "macro", {"tick": 5, "macro_economy": {"sectors": {}}})
        assert store.market_counts() == {"macro": 1}  # legacy row gone, new schema works
        assert store.market_history("macro")[0]["tick"] == 5
    finally:
        store.close()
    # reopening an already-migrated DB must keep its data
    store = GroundStore(db_path=str(db))
    try:
        assert store.market_counts() == {"macro": 1}
    finally:
        store.close()
