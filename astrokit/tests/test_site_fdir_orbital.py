"""step_site FDIR for orbital vehicles (issue #45): never raises, never starves power,
always dodges, handles leak / cryo / thermal / SEL / flare, stays under the ops budget.

    python3 tests/test_site_fdir_orbital.py        (pytest also works)
"""
import os
import random
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

from astrokit import flight2d  # noqa: E402

SCRIPT = os.path.join(ROOT, "flight_sw", "site_fdir_orbital.py")
step = flight2d.load_vm_script(SCRIPT, entry="step_site")
FLOOR = 0.30


def base(**kw):
    t = dict(bus_temp_k=300.0, battery_pct=0.8, loop_a_kpa=250.0, loop_b_kpa=250.0, health=1.0,
             edac_seu_count=0, sel_latched=False, flare_active=False, cme_eta_ticks=-1.0,
             lox_ullage_kpa=100.0, lh2_ullage_kpa=100.0, lch4_ullage_kpa=100.0,
             repair_parts_needed_t=0.0, collision_risk_pct=0.0)
    t.update(kw)
    return t


def test_never_raises_on_missing_keys_and_odd_values():
    assert step({}, {})["evade_conjunction"] is True
    rng = random.Random(7)
    keys = list(base())
    for _ in range(300):
        t = {k: v for k, v in base().items() if rng.random() < 0.5}
        t.update(bus_temp_k=rng.uniform(150, 450), battery_pct=rng.uniform(0, 1),
                 loop_a_kpa=rng.uniform(0, 400), loop_b_kpa=rng.uniform(0, 400),
                 lox_ullage_kpa=rng.uniform(0, 400), lh2_ullage_kpa=rng.uniform(0, 400))
        cmd = step(t, {})
        assert cmd["evade_conjunction"] is True and cmd["duty_cycle"] >= FLOOR
        assert 0.0 <= cmd["heater_kw"] <= 150.0 and 0.0 <= cmd["cryocooler_kw"] <= 120.0
        assert cmd["coolant_loop"] in ("dual", "loop_a", "loop_b", "stowed")
    assert keys  # noqa


def test_duty_never_below_floor_whatever_the_hazard():
    worst = base(bus_temp_k=420.0, battery_pct=0.01, sel_latched=True, flare_active=True,
                 cme_eta_ticks=0.0, lox_ullage_kpa=300.0, loop_a_kpa=10.0)
    assert step(worst, {})["duty_cycle"] >= FLOOR
    for t in (150.0, 250.0, 333.0, 365.0, 395.0, 450.0):
        assert step(base(bus_temp_k=t), {})["duty_cycle"] >= FLOOR


def test_evade_always_without_collision_risk_key():
    t = base()
    t.pop("collision_risk_pct")
    assert step(t, {})["evade_conjunction"] is True
    assert step(base(collision_risk_pct=0.0), {})["evade_conjunction"] is True


def test_leaking_loop_is_isolated():
    assert step(base(loop_a_kpa=120.0), {})["coolant_loop"] == "loop_b"
    assert step(base(loop_b_kpa=120.0), {})["coolant_loop"] == "loop_a"
    assert step(base(), {})["coolant_loop"] == "dual"
    assert step(base(loop_a_kpa=100.0, loop_b_kpa=90.0), {})["coolant_loop"] == "loop_a"


def test_cryo_cooler_then_vent():
    c = step(base(lh2_ullage_kpa=250.0), {})
    assert c["cryocooler_kw"] >= 8.0 and "vent" not in c
    c = step(base(lh2_ullage_kpa=280.0, lox_ullage_kpa=100.0), {})
    assert c["vent"] == {"lh2": 0.2} and c["cryocooler_kw"] > 0.0
    c = step(base(lox_ullage_kpa=290.0, lch4_ullage_kpa=275.0), {})
    assert set(c["vent"]) == {"lox", "lch4"}
    # no cooler without power / thermal room, but still vents
    c = step(base(lh2_ullage_kpa=280.0, battery_pct=0.1), {})
    assert c["cryocooler_kw"] == 0.0 and "lh2" in c["vent"]


def test_thermal_cold_heats_hot_sheds_load():
    c = step(base(bus_temp_k=230.0), {})
    assert c["heater_kw"] > 5.0 and c["coolant_loop"] == "stowed"
    c = step(base(bus_temp_k=360.0), {})
    assert c["duty_cycle"] == FLOOR and c["heater_kw"] == 0.0 and c["coolant_loop"] == "dual"
    assert step(base(bus_temp_k=300.0), {})["duty_cycle"] == 0.5


def test_sel_scrub_repair_and_flare():
    c = step(base(sel_latched=True), {})
    assert c["avionics_power_cycle"] is True and c["duty_cycle"] >= FLOOR
    assert step(base(edac_seu_count=3), {})["edac_scrub"] is True
    assert step(base(health=0.8, repair_parts_needed_t=1.0), {})["auto_repair"] is True
    assert step(base(flare_active=True), {})["duty_cycle"] == FLOOR
    assert step(base(cme_eta_ticks=1.0), {})["duty_cycle"] == FLOOR


def _ops(telem):
    fn = step.__code__.co_filename
    n = [0]

    def tr(frame, event, arg):
        if frame.f_code.co_filename != fn:
            return None
        frame.f_trace_opcodes = True
        if event == "opcode":
            n[0] += 1
        return tr
    sys.settrace(tr)
    try:
        step(telem, {})
    finally:
        sys.settrace(None)
    return n[0]


def test_lint_strict_and_ops_budget():
    r = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "tools", "lint_vm.py"), "--strict",
                        SCRIPT, "step_site"], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    worst = base(bus_temp_k=400.0, sel_latched=True, flare_active=True, lox_ullage_kpa=300.0,
                 lh2_ullage_kpa=300.0, lch4_ullage_kpa=300.0, loop_a_kpa=50.0, edac_seu_count=2,
                 health=0.5, repair_parts_needed_t=1.0)
    assert max(_ops(worst), _ops(base()), _ops({})) < 2400


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn(); n += 1; print("PASS", name)
    print("all %d passed" % n)
