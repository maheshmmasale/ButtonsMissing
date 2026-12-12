"""Tests for astrokit.economy (issue #8).   python3 tests/test_economy.py   (pytest also works)"""
import math
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from astrokit import economy as E  # noqa: E402



def test_nev_formula_and_multipliers():
    assets = [E.Asset("relay", "infra", 1.0, 1_000_000), E.Asset("wreck", "infra", 0.05, 1_000_000),
              E.Asset("lifter", "fleet", 1.0, 500_000)]
    b = E.nev_breakdown(cash=2_000_000, debt=250_000, escrow=100_000, assets=assets)
    assert math.isclose(b["infra_usd"], 1_100_000 + 50_000)
    assert math.isclose(b["fleet_etc_usd"], 500_000)
    assert math.isclose(b["nev_usd"], 2_000_000 + 100_000 + 1_150_000 + 500_000 - 250_000)
    assert b["unvalued_assets"] == []


def test_unknowns_are_reported_not_guessed():
    b = E.nev_breakdown(cash=100.0, debt=0.0, assets=[E.Asset("x", "infra")], stockpiles_t={"lox": 10.0})
    assert b["unvalued_assets"] == ["x"] and b["nev_usd"] == 100.0
    joined = " ".join(b["assumed_parameters"])
    assert "escrow unknown" in joined and "unvalued" in joined and "no mid price for: lox" in joined


def test_stockpile_conservative_parameter():
    p = E.NevParams(stockpile_mult=0.4)
    b = E.nev_breakdown(0.0, 0.0, stockpiles_t={"lox": 100.0}, mid_prices={"lox": 200.0}, params=p)
    assert math.isclose(b["stockpile_usd"], 100 * 200 * 0.4)


def test_spot_buy_and_sell():
    assert math.isclose(E.spot_buy_cost(100.0, 10.0, 0.0), 100 * 1.07 * 10)
    # impact makes bulk dearer than linear, and metals (k=0.0052) dearer than chemicals (k=0.00026)
    chem, bulk = E.spot_buy_cost(100, 500, E.AMM_K_CHEMICAL), E.spot_buy_cost(100, 500, E.AMM_K_BULK)
    assert 100 * 1.07 * 500 < chem < bulk
    assert math.isclose(E.spot_sell_proceeds(100.0, 10.0), 500.0)


def test_export_curve_and_p2p_fee():
    assert math.isclose(E.export_unit_price(480.0, 0.0, 115.0), 480.0)
    assert math.isclose(E.export_unit_price(480.0, 115.0, 115.0), 480.0 / 1.65)
    assert E.export_revenue(480.0, 115.0, 115.0) < 480.0 * 115.0
    assert math.isclose(E.p2p_net(1000.0), 995.0)


def test_rfp_bid_margin_math():
    d = E.price_rfp_bid("rfp-1", ceiling=1_000_000, cost=500_000, target_margin=0.20)
    assert d.bid and math.isclose(d.ask_payout, 600_000) and math.isclose(d.margin, 0.20)
    assert math.isclose(d.bond_escrow, 60_000) and d.action() == {"kind": "submit_rfp_bid", "rfp_id": "rfp-1", "ask_payout": 600000.0}
    assert any("margin = " in line for line in d.math)


def test_rfp_bid_clamps_and_refuses():
    low = E.price_rfp_bid("r", ceiling=1_000_000, cost=100_000)          # 120k < 35% floor -> 350k
    assert low.ask_payout == 350_000
    over = E.price_rfp_bid("r", ceiling=1_000_000, cost=980_000)         # cost+5% > ceiling
    assert not over.bid and over.action() is None
    hi = E.price_rfp_bid("r", ceiling=1_000_000, cost=900_000, target_margin=0.50)  # capped at ceiling
    assert hi.ask_payout == 1_000_000
    assert not E.price_rfp_bid("r", 1_000_000, 0.0).bid


def test_stockpile_factor_matches_catalog():
    import json, pathlib
    company = json.loads((pathlib.Path(__file__).parent / "data" / "catalog_live.json").read_text())["economy"]["company"]
    assert E.NevParams().stockpile_mult == company["inventory_liquidation_factor"] == 0.85
    assert E.SURFACE_INVENTORY_LIQUIDATION == company["surface_inventory_liquidation_factor"]
    assert E.MATCH_END_TICK == json.loads((pathlib.Path(__file__).parent / "data" / "catalog_live.json").read_text())["meta"]["default_match_ticks"]


def test_spend_gate_from_a_cutoff():
    cutoff = datetime(2026, 12, 12, 22, 0, tzinfo=timezone.utc)   # any caller-chosen cutoff; the fixed 2 PM rule is gone (issue 92)
    acts = [{"kind": "build_assembly"}, {"kind": "spot_trade", "delta_tonnes": 5}, {"kind": "spot_trade", "delta_tonnes": -5},
            {"kind": "repay_credit"}, {"kind": "post_market_order", "side": "sell"}, {"kind": "post_market_order", "side": "buy"}]
    before = datetime(2026, 12, 12, 21, 59, tzinfo=timezone.utc)
    after = datetime(2026, 12, 12, 22, 0, tzinfo=timezone.utc)
    assert E.gate_actions(acts, before, cutoff) == (acts, [])
    allowed, blocked = E.gate_actions(acts, after, cutoff)
    assert [a["kind"] for a in blocked] == ["build_assembly", "spot_trade", "post_market_order"]
    assert len(allowed) == 3


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)


def test_econ_check_each_rejection_rule():
    asset = {"envelope": "revenue_asset", "cost_usd": 250_000, "p_success": 0.7, "rev_per_tick": 1_000,
             "ticks_to_revenue": 5, "build_usd": 250_000, "fuel_usd": 133_000, "lifter_loss_usd": 199_000}
    ok, why = E.econ_check(asset, cash=3_000_000, spent_by_envelope={}, ticks_left=5_000)
    assert ok and "earns $3,496,500" in why
    assert "reserve" in E.econ_check(asset, 600_000, {}, 5_000)[1]                             # 600k - 250k < 400k floor
    assert "over the $700,000 cap" in E.econ_check(asset, 3_000_000, {"revenue_asset": 500_000}, 5_000)[1]
    assert "NEV-negative" in E.econ_check(asset, 3_000_000, {}, 400)[1]                        # too late to earn it back
    assert not E.econ_check({"envelope": "pad", "cost_usd": 650_000}, 3_000_000, {}, 5_000)[0]  # pads are $0 unless approved
    assert not E.econ_check({"envelope": "mystery", "cost_usd": 1}, 3_000_000, {}, 5_000)[0]    # fails closed
    loan = {"envelope": "launch", "cost_usd": 0, "kind": "draw_credit", "payback_ticks": 800}
    assert "over the 500 limit" in E.econ_check(loan, 3_000_000, {}, 5_000)[1]
    assert E.econ_check({**loan, "payback_ticks": 300}, 3_000_000, {}, 5_000)[0]
    assert E.econ_check({"envelope": "hitl", "cost_usd": 2_000}, 3_000_000, {"hitl": 10_000}, 5_000)[0]


def test_endgame_rules():
    lh2 = {"kind": "spot_trade", "commodity": "lh2", "delta_tonnes": 16}
    assert not E.endgame_check(lh2, ticks_left=5_000)[0] and E.endgame_check(lh2, 5_000, ticks_to_launch=10)[0]
    for a in ({"kind": "submit_rfp_bid"}, {"kind": "spot_trade", "commodity": "lox", "delta_tonnes": -50},
              {"kind": "spot_trade", "commodity": "lox", "delta_tonnes": 50}):
        assert E.endgame_check(a, 5_000)[0] and not E.endgame_check(a, 600)[0]
    assert E.endgame_check({"kind": "repay_credit"}, 10)[0]
    assert E.endgame_todo(601, 100_000) == []
    assert len(E.endgame_todo(600, 100_000)) == 1 and "repay" in E.endgame_todo(50, 100_000)[1]
    assert len(E.endgame_todo(50, 0)) == 1
