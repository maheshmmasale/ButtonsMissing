"""Ascent scripts must survive missing telemetry keys (HITL #5 flight 2: KeyError 'body_mu_m3_s2' at T+0).

    python3 tests/test_ascent_robust_telem.py        (pytest also works)
"""
import copy
import math
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

from astrokit import flight2d, vehicles  # noqa: E402

FL = os.path.join(ROOT, "flight_sw")
SCRIPTS = {
    "ascent": (os.path.join(FL, "ascent.py"), None),
    "starter_0t": (os.path.join(FL, "ascent_starter_0t.py"), 0.0),
    "starter_10t": (os.path.join(FL, "ascent_starter_10t.py"), 10.0),
    "starter_11_6t": (os.path.join(FL, "ascent_starter_11_6t.py"), 11.6),
}


def _vehicle(payload):
    if payload is None:
        sys.path.insert(0, os.path.join(ROOT, "examples"))
        from ascent2d_demo import VEHICLE
        return flight2d.build_vehicle(copy.deepcopy(VEHICLE["stages"]), VEHICLE["fairing"], VEHICLE["payload_mass_t"]), \
            dict(lat_deg=0.05, az_deg=87.5, target_alt_m=400e3, elevation_m=22.0, live_wind_shear_ms=7.12)
    return vehicles.starter_lifter(payload_t=payload), dict(vehicles.STARTER_PAD)


def _snapshots(path, payload):
    """(telem, mem) just before the step at T+0, in S1, at separation, in S2, near SECO."""
    veh, pad = _vehicle(payload)
    step = flight2d.load_vm_script(path)
    snaps, state = [], {"n": 0, "stage": 0}

    def spy(telem, mem):
        n = state["n"]
        state["n"] += 1
        new_stage = telem["stage_idx"] != state["stage"]
        state["stage"] = telem["stage_idx"]
        if n in (0, 40, 400) or new_stage or telem["t"] in (200.0, 300.0):
            snaps.append((dict(telem), copy.deepcopy(mem)))
        return step(telem, mem)

    r = flight2d.fly_ascent(spy, veh, **pad)
    assert r["outcome"] == "orbit", (path, r["outcome"])
    return step, snaps


def _valid(cmd):
    assert isinstance(cmd, dict)
    assert 0.0 <= cmd["throttle"] <= 1.0 and math.isfinite(cmd["throttle"])
    assert -90.0 <= cmd["pitch_deg"] <= 90.0 and math.isfinite(cmd["pitch_deg"])
    if "active_engines" in cmd:
        assert isinstance(cmd["active_engines"], int) and cmd["active_engines"] >= 1


def test_every_single_missing_key_never_raises():
    for name, (path, payload) in SCRIPTS.items():
        step, snaps = _snapshots(path, payload)
        assert len(snaps) >= 4
        for telem, mem in snaps:
            for key in telem:
                t = {k: v for k, v in telem.items() if k != key}
                _valid(step(t, copy.deepcopy(mem)))


def test_all_keys_missing_at_t0_and_mid_flight_never_raises():
    for name, (path, payload) in SCRIPTS.items():
        step, snaps = _snapshots(path, payload)
        _valid(step({}, {}))
        for telem, mem in snaps:
            _valid(step({}, copy.deepcopy(mem)))
            only_one = {"alt_m": telem["alt_m"]}
            _valid(step(only_one, copy.deepcopy(mem)))


def test_flight_with_random_dropouts_never_script_errors():
    rng = random.Random(3)
    for name, (path, payload) in SCRIPTS.items():
        veh, pad = _vehicle(payload)
        step = flight2d.load_vm_script(path)

        def spy(telem, mem):
            t = {k: v for k, v in telem.items() if rng.random() > 0.3}
            return step(t, mem)

        r = flight2d.fly_ascent(spy, veh, **pad)
        assert r["error"] is None, (name, r["error"])


def test_first_step_blank_then_normal_flight_still_orbits():
    """The flight-2 failure: T+0 telemetry lacked body_mu_m3_s2 (and maybe more); later steps were fine."""
    for name, (path, payload) in SCRIPTS.items():
        veh, pad = _vehicle(payload)
        step = flight2d.load_vm_script(path)
        n = [0]

        def spy(telem, mem):
            n[0] += 1
            if n[0] == 1:
                return step({k: v for k, v in telem.items() if k in ("t", "alt_m")}, mem)
            return step(telem, mem)

        r = flight2d.fly_ascent(spy, veh, **pad)
        assert r["outcome"] == "orbit" and r["error"] is None, (name, r["outcome"], r["error"])


def test_no_unguarded_telem_subscripts_in_uploaded_scripts():
    import re
    for name, (path, _) in SCRIPTS.items():
        bad = [i + 1 for i, line in enumerate(open(path)) if re.search(r'telem\[', line) and not line.lstrip().startswith(("#", '"""'))]
        assert not bad, (name, bad)


def test_no_multiline_string_literals():
    """The server's VM lexer rejects them (the runtime preflight lint caught one for free)."""
    import tokenize
    for name, (path, _) in SCRIPTS.items():
        with open(path, "rb") as fh:
            bad = [t.start[0] for t in tokenize.tokenize(fh.readline) if t.type == tokenize.STRING and t.start[0] != t.end[0]]
        assert not bad, (name, bad)


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn(); n += 1; print("PASS", name)
    print("all %d passed" % n)
