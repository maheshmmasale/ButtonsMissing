"""Ledger adapter tests for issue #8 (fake local SQLite ledger; no live server)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# append (not insert): astrokit/ also contains a ground_segment package that must not shadow ours (#11)
sys.path.append(os.path.join(os.path.dirname(__file__), "..", "..", "astrokit"))

from ground_segment.db import GroundStore  # noqa: E402
from ground_segment.economy_ledger import decide_and_log_bid, find_bid_receipts, ledger_nev  # noqa: E402


def _store(tmp_path: Path) -> GroundStore:
    store = GroundStore(db_path=str(tmp_path / "l.db"))
    store.set_cache("whoami", {"net_economic_value": 4_000_000.0})
    store.persist_packet(1, {"seq": 1, "tick": 7, "kind": "telemetry_pulse", "data": {
        "tick": 7, "cash": 3_000_000.0, "credit_debt": 250_000.0, "escrowed_cash": 100_000.0,
        "assemblies": [
            {"assembly_id": "lifter", "node_id": "earth_kourou", "health": 1.0},
            {"assembly_id": "relay", "node_id": "leo", "health": 1.0},
            {"assembly_id": "dead", "node_id": "leo", "health": 0.04},
        ]}})
    return store


def test_nev_from_ledger_with_parameters(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        b = ledger_nev(store, asset_values={"lifter": 500_000.0, "relay": 1_000_000.0, "dead": 1_000_000.0})
        assert b["tick"] == 7 and b["escrow_usd"] == 100_000.0
        assert b["infra_usd"] == 1_100_000.0 + 50_000.0 and b["fleet_etc_usd"] == 500_000.0
        assert b["nev_usd"] == 3_000_000 + 100_000 + 1_150_000 + 500_000 - 250_000
        assert b["delta_vs_server_usd"] == b["nev_usd"] - 4_000_000.0
    finally:
        store.close()


def test_unvalued_assets_listed_and_empty_ledger(tmp_path: Path) -> None:
    store = _store(tmp_path)
    try:
        assert sorted(ledger_nev(store)["unvalued_assets"]) == ["dead", "lifter", "relay"]
        assert ledger_nev(GroundStore(db_path=str(tmp_path / "empty.db")))["nev_usd"] is None
    finally:
        store.close()


def test_bid_decision_logged_with_margin_math(tmp_path: Path, capsys) -> None:
    d = decide_and_log_bid("rfp-42", ceiling=1_000_000.0, cost=500_000.0)
    rec = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rec["event"] == "rfp_bid_decision" and rec["margin"] == d.margin and rec["ask_payout"] == 600_000.0
    assert any("margin" in line for line in rec["math"])
    store = GroundStore(db_path=str(tmp_path / "r.db"))
    try:
        store.persist_packet(1, {"seq": 1, "tick": 9, "kind": "action_receipt", "data": {"ok": True, "summary": "bid accepted rfp-42", "tick": 9}})
        assert len(find_bid_receipts(store, "rfp-42")) == 1 and find_bid_receipts(store, "rfp-9") == []
    finally:
        store.close()
