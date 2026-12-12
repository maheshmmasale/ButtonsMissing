"""Tests for astrokit.economy (issue #8).   python3 tests/test_economy.py   (pytest also works)"""
import math
import os
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from astrokit import economy as E  # noqa: E402

LA = "America/Los_Angeles"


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


def test_spend_gate_from_2pm():
    cutoff = E.cutoff_today(datetime(2026, 12, 12, 20, 0, tzinfo=timezone.utc), tz_name=LA)   # 14:00 PST = 22:00 UTC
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
