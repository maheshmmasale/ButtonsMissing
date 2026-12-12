"""Offline pricing, feasibility and review envelope checks."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from economy.first_asset import CAP, FRAME, build_draft, compare
from economy.payback import HOME


def scenarios(kbps=5400, tick=0, launch_usd=133_000):
    prices = {
        FRAME: 34000,
        "radiator": 9000,
        "compute_cluster": 72000,
        "battery_bank": 16000,
        "solar_array": 15000,
        "solar_power_transmitter": 68000,
    }
    cat = {
        "modules": [
            {
                "kind": k,
                "slot_capacity": 8,
                "import_cost": v,
                "mass_t": 1,
                "power_draw_kw": 1,
                "heat_gen_kw": 1,
                "heat_reject_kw": 2,
                "power_gen_kw": 420 if k == "solar_power_transmitter" else 0,
            }
            for k, v in prices.items()
        ],
        "earth_spaceports": [{"id": HOME, "manufacturing_cost_mult": 1.25}],
        "economy": {"company": {"earth_import_markup": 1.25}},
        "meta": {"default_match_ticks": 10080, "sim_hours_per_tick": 8.64},
    }
    sectors = {
        s: {"base_price_usd": price, "tick_world_supply": qty, "demand_capacity": 100}
        for s, price, qty in (("beamed_energy", 480, 30), ("orbital_compute", 620, 270))
    }
    return compare(
        cat, sectors, tick, earning_ticks=4000, pass_kbps=kbps, launch_usd=launch_usd
    )


def test_insured_costs_and_ranking():
    choices = scenarios()["cases"]
    compute = choices["compute_leo"]
    power = choices["power_leo"]
    assert compute["insured_usd"] == 249750
    assert compute["register_draft"]["modules"].count("radiator") == 2
    assert compute["stacked_usd"] > CAP
    assert power["insured_usd"] == 241650
    assert not power["within_cap_both"]
    assert choices["single_power_leo"]["within_cap_both"]
    assert not choices["power_geo"]["fits_starter"]
    assert power["net_cash_price_down_20_usd"] > compute["net_cash_price_down_20_usd"]
    assert power["failed_launch_no_payout_usd"] == -374650


def test_downlink_and_horizon():
    assert scenarios(0)["cases"]["compute_leo"]["payback_ticks"] is None
    assert (
        scenarios(1200)["cases"]["compute_leo"]["gross_usd_per_tick"]
        < scenarios()["cases"]["compute_leo"]["gross_usd_per_tick"]
    )
    assert scenarios(9800) == scenarios()
    assert scenarios(tick=10079)["earning_ticks"] == 1
    assert scenarios(tick=10080)["cases"]["power_leo"]["net_cash_usd"] == -374650
    with pytest.raises(ValueError):
        scenarios(float("nan"))


def test_build_review():
    for ref, amount in [
        ("", 100),
        ("id", True),
        (None, 100),
        ("id", CAP + 1),
        ("id", 0),
        ("id", float("nan")),
    ]:
        with pytest.raises(ValueError):
            build_draft(ref, amount)
    draft = build_draft("id", CAP)
    assert draft["insured"] and draft["packed"] and draft["blueprint_id"] == "id"


def test_replacement_lifter():
    old = scenarios()["cases"]["power_leo"]
    new = scenarios(launch_usd=333_000)["cases"]["power_leo"]
    assert new["net_cash_usd"] == round(old["net_cash_usd"] - 200_000, 2)
    assert new["payback_ticks"] > old["payback_ticks"]
    with pytest.raises(ValueError):
        scenarios(launch_usd=-1)
