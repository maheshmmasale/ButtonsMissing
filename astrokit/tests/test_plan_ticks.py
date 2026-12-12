"""plan_ticks against the recorded live catalog (whole departure ticks)."""
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from astrokit import catalog, plan_ticks, transfer  # noqa: E402

with open(os.path.join(HERE, "data", "catalog_live.json")) as fh:
    CAT = json.load(fh)
NODES = catalog.prepare_catalog(CAT)["nodes"]
NOW = CAT["tick"]
FROM, TO = "leo_equatorial", "geo_ring"


def test_leo_geo_integer_tick_plan():
    p = plan_ticks.plan_transfer(NODES, FROM, TO, NOW)
    assert p is not None
    assert isinstance(p["depart_tick"], int)
    assert NOW + 2 <= p["depart_tick"] <= NOW + 40
    assert 3500 < p["dv_total_ms"] < 5000, p
    assert math.isclose(p["dv_total_ms"],
                        p["dv_eject_ms"] + p["dv_capture_ms"], rel_tol=1e-9)
    assert p["arrive_tick"] > p["depart_tick"]


def test_chosen_tick_is_no_worse_than_others():
    p = plan_ticks.plan_transfer(NODES, FROM, TO, NOW)
    tofs = plan_ticks._default_tofs(
        {n["id"]: n for n in NODES}, FROM, TO)
    for t in (NOW + 2, NOW + 9, NOW + 17, NOW + 28, NOW + 40):
        best, _ = transfer.porkchop(NODES, FROM, TO, [t], tofs)
        assert p["dv_total_ms"] <= best["dv_total"] * 1000.0 + 1e-6


def test_dv_available_hand_computation():
    expect = 463.7 * 9.80665 * math.log((14.2 + 25.3) / 14.2)
    assert abs(plan_ticks.dv_available_ms(14.2, 25.3, 463.7) - expect) < 1e-9
    assert 4600 < expect < 4700


def test_reachable():
    r = plan_ticks.reachable(NODES, FROM, 4650.0, NOW,
                             targets=[TO, "meo_ring", "mars"])
    ids = [x["to"] for x in r]
    assert TO in ids and "mars" not in ids
    assert all(x["margin_ms"] >= 0 for x in r)
    assert [x["dv_total_ms"] for x in r] == sorted(x["dv_total_ms"]
                                                   for x in r)
    assert plan_ticks.reachable(NODES, FROM, 1000.0, NOW,
                                targets=[TO, "mars"]) == []
