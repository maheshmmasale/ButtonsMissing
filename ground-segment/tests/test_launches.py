"""Launches panel: HITL flight-stand result files + live flight_logs, never writing the ledger."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from fastapi.testclient import TestClient

from ground_segment.api import create_app
from ground_segment.config import Settings
from ground_segment.control_loop import ControlLoopRuntimeState
from ground_segment.db import GroundStore
from ground_segment.ingestor import IngestorRuntimeState
from ground_segment.launches import LaunchLog

FIXTURES = Path(__file__).parent / "data" / "hitl"
HTML = {"Accept": "text/html"}


def _copy_fixtures(dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for i, name in enumerate(sorted(os.listdir(FIXTURES))):
        shutil.copy2(FIXTURES / name, dst / name)
    # request file must predate its result (15 min window): pin mtimes deterministically
    os.utime(dst / "test_stand_request_starter.json", (1_000_000, 1_000_000))
    os.utime(dst / "test_stand_result_starter1.json", (1_000_060, 1_000_060))
    for n in range(1, 5):
        os.utime(dst / f"test_stand_result_run{n}.json", (900_000 + n, 900_000 + n))


def _settings() -> Settings:
    return Settings(spacerace_api_url="", spacerace_api_token="", spacerace_site_gate="", database_url="", db_path="",
                    host="127.0.0.1", port=8080, control_tick_seconds=0.1, internal_api_key="k",
                    anthropic_api_key="", durable_api_key="")


def test_imports_real_runs_dedupes_and_pairs_requests(tmp_path: Path) -> None:
    d = tmp_path / "hitl"
    _copy_fixtures(d)
    shutil.copy2(d / "test_stand_result_run4.json", d / "test_stand_result.json")  # same run under 2 names
    lz = LaunchLog(str(d), str(tmp_path / "launches.db")).summary(None)
    assert lz["tests"] == 5 and lz["test_orbits"] == 1 and lz["spent_usd"] == 10_000.0
    top = lz["entries"][0]
    assert top["vehicle"] == "Starter Lifter" and top["reason"] == "ORBIT" and top["payload_t"] == 0
    assert round(top["peri_km"]) == 264 and len(top["script_sha12"]) == 12
    assert round(lz["best_peri_km"]) == 264
    reasons = {e["file"]: e["reason"] for e in lz["entries"]}
    assert reasons["test_stand_result_run1.json"] == "SCRIPT ERROR"
    assert reasons["test_stand_result_run2.json"] == "SUBORBITAL"
    assert all(e["blueprint_id"] == "bp-37389" for e in lz["entries"] if "run" in e["file"])


def test_rescans_only_on_change_and_keeps_overwritten_runs(tmp_path: Path) -> None:
    d = tmp_path / "hitl"
    _copy_fixtures(d)
    log = LaunchLog(str(d), str(tmp_path / "launches.db"))
    assert log.summary(None)["tests"] == 5
    sig = log._signature
    log.scan()
    assert log._signature is sig  # unchanged listing: no rescan
    shutil.copy2(d / "test_stand_result_run1.json", d / "test_stand_result_starter1.json")  # overwrite a file
    assert log.summary(None)["tests"] == 5  # the overwritten starter run is still on the board


def test_empty_missing_and_malformed_dirs(tmp_path: Path) -> None:
    assert LaunchLog(str(tmp_path / "nope"), "").summary(None)["tests"] == 0
    d = tmp_path / "bad"
    d.mkdir()
    (d / "test_stand_result_x.json").write_text("{not json")
    (d / "test_stand_result_y.json").write_text(json.dumps(["list"]))
    (d / "test_stand_result_z.json").write_text(json.dumps({"no": "outcome"}))
    log = LaunchLog(str(d), "")
    lz = log.summary(None)
    assert lz["tests"] == 0 and len(lz["skipped_files"]) == 3


def test_panel_on_both_views_live_rows_and_json_is_additive(tmp_path: Path) -> None:
    d = tmp_path / "hitl"
    _copy_fixtures(d)
    store = GroundStore(db_path=str(tmp_path / "ledger.db"))
    try:
        store.persist_packet(1, {"seq": 1, "tick": 5, "kind": "telemetry_pulse", "data": {"cash": 1.0}})
        store.persist_packet(1, {"seq": 2, "tick": 9, "kind": "flight_playback", "data": {
            "id": "flt_live1", "assembly_id": "asm_starter_lifter_1", "outcome": "success", "phase": "ascent",
            "diagnostic": "Orbit achieved", "achieved_apoapsis_m": 300_000.0, "achieved_periapsis_m": 270_000.0,
            "peak_q_pa": 25_000.0, "peak_g_load": 5.0}})
        log = LaunchLog(str(d), str(tmp_path / "launches.db"))
        client = TestClient(create_app(_settings(), store, IngestorRuntimeState(), ControlLoopRuntimeState(), launch_log=log))
        body = client.get("/status").json()
        assert body["healthy"] in (True, False) and "last_tick" in body  # old keys intact
        lz = body["mission_control"]["launches"]
        assert lz["live"] == 1 and lz["tests"] == 5 and round(lz["best_peri_km"]) == 270
        assert any(e["kind"] == "LIVE" and e["orbit"] for e in lz["entries"])
        floor = client.get("/status", headers=HTML).text
        assert "LAUNCHES" in floor and "HITL TEST" in floor and ">ORBIT<" in floor and ">LIVE<" in floor
        assert "SUBORBITAL" in floor and "264 × 297 km" in floor
        compact = client.get("/status?view=compact", headers=HTML).text
        assert "<h2>Launches<span>" in compact and "Starter Lifter" in compact
        assert store._fetchone("SELECT name FROM sqlite_master WHERE name = 'hitl_runs'") is None
    finally:
        store.close()
