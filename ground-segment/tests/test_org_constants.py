import json
from pathlib import Path

import pytest

from ground_segment.org import constants as k
from ground_segment.org import scoring

CATALOG = Path(__file__).with_name("data_org_catalog_t3994.json")   # trimmed live /v1/catalog at tick 3994


def test_constants_match_recorded_catalog():
    c = json.loads(CATALOG.read_text())
    mods = {m["kind"]: m for m in c["modules"]}
    site = next(s for s in c["earth_spaceports"] if s["id"] == k.HOME_SITE)
    assert site["manufacturing_cost_mult"] == k.MANUFACTURING_MULT
    assert sum(mods[m]["import_cost"] for m in k.POWER_KIT_MODULES) * k.MANUFACTURING_MULT == k.POWER_KIT_COST_USD
    assert sum(mods[m]["mass_t"] for m in k.POWER_KIT_MODULES) == pytest.approx(k.POWER_KIT_MASS_T)
    assert k.POWER_KIT_MASS_T <= k.LEO_PAYLOAD_T
    kw = 2 * mods["solar_power_transmitter"]["power_gen_kw"]
    assert kw * k.SIM_HOURS_PER_TICK / 1000 * k.LEO_COUPLING * k.LEO_SUNLIT == pytest.approx(k.POWER_KIT_MWH_PER_TICK, abs=0.01)
    eco = c["economy"]["company"]
    assert eco["hull_insurance_premium"] == k.INSURANCE_PREMIUM and eco["hull_insurance_payout"] == k.INSURANCE_PAYOUT
    assert eco["credit_interest_per_tick"] == k.CREDIT_INTEREST_PER_TICK and eco["salvage_value_factor"] == k.SALVAGE_FACTOR
    assert c["meta"]["default_match_ticks"] == k.MATCH_END_TICK and c["meta"]["sim_hours_per_tick"] == k.SIM_HOURS_PER_TICK


def test_one_reserve_floor():
    assert scoring.RESERVE_FLOOR_USD == k.RESERVE_FLOOR_USD
