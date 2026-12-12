"""#47: the orbit mission spec (FDIR-guarded, hash-checked, capacity-safe fuel, weather gate)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ground_segment.control_loop import ControlLoop
from ground_segment.missions import validate_spec
from ground_segment.orbit_mission import (
    ACTION_FIELDS,
    STARTER_CAPACITY_T,
    WEATHER_DAN,
    WEATHER_ISSUE_47,
    MissionRefused,
    assert_fdir_before_launch,
    check_action_fields,
    first_orbit_mission,
    fuel_plan,
    sha12,
)

REPO = Path(__file__).resolve().parents[2]
ASCENT_0T = (Path(__file__).parent / "data/qualified_0t.txt").read_text()
ASCENT_10T = (Path(__file__).parent / "data/qualified_10t.txt").read_text()
FDIR = "def step_site(telem, mem):\n    return {'duty_cycle': 0.3, 'evade_conjunction': True}\n"


def _spec(**kw):
    args = dict(ascent_source=ASCENT_0T, fdir_source=FDIR, fdir_sha12=sha12(FDIR), assembly_id="asm-38246")
    args.update(kw)
    return first_orbit_mission(**args)


def test_exact_ordered_batches_all_fields_valid():
    spec = _spec()
    assert [s["name"] for s in spec["steps"]] == [
        "buy_lox", "buy_lch4", "buy_lh2", "refuel", "upload_fdir", "bind_fdir", "upload_ascent", "bind_ascent", "launch"]
    assert validate_spec(spec) == []
    for s in spec["steps"]:
        assert len(s["actions"]) == 1  # one batch per step
        for a in s["actions"]:
            assert a["kind"] in ACTION_FIELDS and check_action_fields(a) == []
    launch = spec["steps"][-1]
    assert launch["actions"][0] == {"kind": "launch_transit", "assembly_id": "asm-38246", "destination_node": "leo_equatorial",
                                    "launch_azimuth_deg": 87.5, "weather_override": False}
    assert launch["receipt"] == {"contains": ["ORBIT ACHIEVED (flt-"]}  # live text; no assembly id in it
    assert spec["steps"][0]["receipt"] == {"contains": ["bought 414.00t lox"]}
    assert spec["steps"][5]["receipt"]["contains"][-1] == "asm-38246"
    assert launch["evidence"]["kind"] == "flight_playback" and launch["evidence"]["success"] == {"outcome": "success"}
    assert launch["require_weather"] == "clear;max_shear_ms=30;max_lightning=0.15"
    assert spec["steps"][5]["actions"][0] == {"kind": "bind_site_autonomy", "assembly_id": "asm-38246",
                                              "program_id": f"bm-fdir-{sha12(FDIR)}"}


def test_fuel_never_exceeds_tank_capacity_and_buys_cover_refuel():
    buy, refuel = fuel_plan()
    assert sum(refuel.values()) <= STARTER_CAPACITY_T
    assert refuel == {"lox": 414.1, "lch4": 90.2, "lh2": 15.7} or sum(refuel.values()) <= 520.0
    assert all(buy[c] >= refuel[c] and buy[c] <= 500 for c in refuel)
    _, tight = fuel_plan(stages=(("methalox", 410.0), ("hydrolox", 110.0)), capacity_t=519.0)
    assert sum(tight.values()) <= 519.0 + 1e-9


def test_hash_checks():
    assert sha12(ASCENT_0T) == "b62521931af0" and sha12(ASCENT_10T) == "6b0e39ecdbef"
    with pytest.raises(MissionRefused, match="not HITL-qualified"):
        _spec(ascent_source=ASCENT_0T + "\n# tweak\n")
    with pytest.raises(MissionRefused, match="qualified with 0 t"):
        _spec(payload_t=10.0)
    assert _spec(ascent_source=ASCENT_10T, payload_t=10.0)["ascent_sha12"] == "6b0e39ecdbef"
    with pytest.raises(MissionRefused, match="FDIR program sha12"):
        _spec(fdir_sha12="000000000000")


def test_refuses_to_launch_without_fdir():
    for kw in ({"fdir_source": None}, {"fdir_sha12": None}, {"fdir_source": ""}):
        with pytest.raises(MissionRefused, match="site-autonomy"):
            _spec(**kw)
    spec = _spec()
    spec["steps"] = [s for s in spec["steps"] if s["name"] not in ("upload_fdir", "bind_fdir")]
    with pytest.raises(MissionRefused, match="without a bound"):
        assert_fdir_before_launch(spec)
    spec = _spec()
    spec["steps"][-1]["actions"][0]["weather_override"] = True
    with pytest.raises(MissionRefused, match="weather_override"):
        assert_fdir_before_launch(spec)


@pytest.mark.parametrize("wx,dan,issue47", [
    ({"clearance": "clear", "wind_shear_ms": 7.0, "lightning_risk": 0.0}, True, True),
    ({"clearance": "clear", "wind_shear_ms": 31.0, "lightning_risk": 0.0}, False, True),
    ({"clearance": "clear", "wind_shear_ms": 7.0, "lightning_risk": 0.2}, False, False),
    ({"clearance": "caution", "wind_shear_ms": 40.0, "lightning_risk": 0.1}, False, True),
    ({"clearance": "caution", "wind_shear_ms": 46.0, "lightning_risk": 0.1}, False, False),
    ({"clearance": "scrub", "wind_shear_ms": 7.0, "lightning_risk": 0.0}, False, False),
])
def test_control_loop_weather_gate_thresholds(wx, dan, issue47):
    for rule, want in ((WEATHER_DAN, dan), (WEATHER_ISSUE_47, issue47)):
        ok, reason = ControlLoop.is_directive_ready({"require_weather": rule.directive()}, {"tick": 1, "home_weather": wx})
        assert ok is want, (rule, wx, reason)
    # old plain form still works
    assert ControlLoop.is_directive_ready({"require_weather": "clear,caution"}, {"tick": 1, "home_weather": {"clearance": "caution"}})[0]

@pytest.mark.parametrize("payload",[0,10])
def test_current_script_must_have_its_own_qualification(payload):
    from ground_segment.orbit_mission import QUALIFIED_ASCENT
    current=(REPO / f"astrokit/flight_sw/ascent_starter_{payload}t.py").read_text()
    if QUALIFIED_ASCENT.get(sha12(current))==payload:
        assert _spec(ascent_source=current,payload_t=payload)["ascent_sha12"]==sha12(current)
    else:
        with pytest.raises(MissionRefused):
            _spec(ascent_source=current,payload_t=payload)
