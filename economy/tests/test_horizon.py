"""One horizon, one launch model, thermal law, demand growth. Offline: conftest points DATA at tests/data."""
import json

from conftest import FIXTURES
from economy import costs, decision, first_asset, horizon, launch_decision, nev_model, payback
from economy.nev_model import launch_econ

CAT = json.loads((FIXTURES / "catalog.json").read_text())


def test_one_horizon_everywhere():
    assert horizon.END_TICK == CAT["meta"]["default_match_ticks"] == costs.HORIZON_TICKS == payback.MATCH_TICKS
    assert horizon.ticks_left(1000) == 9080 and horizon.ticks_left(1000, 5) == 9075 and horizon.ticks_left(20_000) == 0
    # every module that counts earning ticks uses the same function
    assert decision.ticks_left is payback.ticks_left is first_asset.ticks_left is launch_decision.horizon_ticks_left is horizon.ticks_left


def test_launch_econ_cases():
    build, rev, ticks = 200_000, 100, 1000
    ok = launch_econ(1.0, build, rev, ticks, launch_cost=300_000)                 # success, lifter expended
    assert ok["d_nev"] == -300_000 - 200_000 + 200_000 * 0.8 * 1.10 + 100_000
    bad = launch_econ(0.0, build, rev, ticks, launch_cost=300_000)                # failure, uninsured: keep the 0.05x wreck
    assert bad["d_nev"] == -500_000 + 200_000 * 0.8 * 0.05
    ins = launch_econ(0.0, build, rev, ticks, launch_cost=300_000, insured=True)  # failure, insured: pay 8%, get 45% back
    assert abs(ins["d_nev"] - (bad["d_nev"] - 0.08 * build + 0.45 * build)) < 1e-6
    rec = launch_econ(1.0, build, rev, ticks, launch_cost=300_000, vehicle_value_kept=50_000)   # booster recovered
    assert rec["d_nev"] == ok["d_nev"] + 50_000
    p = launch_econ(0.5, build, rev, ticks)["breakeven"]
    assert abs(launch_econ(p, build, rev, ticks)["d_nev"]) < 1e-6                 # break-even P really is break-even
    assert abs(nev_model.INSURANCE_BREAK_EVEN_P_FAIL - 0.1778) < 1e-4
    assert nev_model.LAUNCH_COST_USD == 381_739


def test_stockpile_and_appraisal_constants_match_catalog():
    assert nev_model.APPRAISAL == CAT["economy"]["company"]["salvage_value_factor"]
    assert (nev_model.INSURANCE_PREMIUM, nev_model.INSURANCE_PAYOUT) == (
        CAT["economy"]["company"]["hull_insurance_premium"], CAT["economy"]["company"]["hull_insurance_payout"])


def test_t4_thermal_one_radiator_cooks_compute_two_is_fine():
    mods = {m["kind"]: m for m in CAT["modules"]}

    def temp(parts):
        items = [mods[k] for k in (first_asset.FRAME, *parts)]
        return payback.bus_temp_k(sum(m["heat_gen_kw"] for m in items), sum(m["heat_reject_kw"] for m in items))

    one = ("compute_cluster",) + ("solar_array",) * 3 + ("radiator", "battery_bank")
    assert 335 < temp(one) < 337                       # nameplate says 193 kW < 210 kW "fits"; the T^4 law says 336 K, over the 335 K limit
    assert 300 < temp(first_asset.COMPUTE) < 310       # two radiators: about 306 K
    assert temp(first_asset.POWER) < 345
    cases = first_asset.compare(*payback.load(), earning_ticks=100, pass_kbps=5400, launch_usd=133_000)["cases"]
    assert all(c["thermal_ok"] for c in cases.values())
    assert payback.evaluate("Compute sat, LEO", *payback.load())["thermal_ok"]


def test_demand_cap_growth_raises_late_prices():
    cat, sectors, tick = payback.load()
    s = sectors["orbital_compute"]
    assert payback.avg_price_to_end("orbital_compute", s, 4.5, tick) > payback.price(s, 4.5)
    assert payback.avg_price_to_end("rare_metals", sectors["rare_metals"], 0, tick) == payback.price(sectors["rare_metals"])
    # the growth rate reproduces the catalog: 90 x (1 + 0.42 x 432/10080) = 91.62
    assert abs(90 * (1 + 0.42 * cat["tick"] / 10_080) - cat["macro_economy"]["sectors"]["orbital_compute"]["demand_capacity"]) < 0.01
