"""Starter Lifter (bp_starter_lifter_mk1) ascent qualification in the twin.

The real blueprint: S1 methalox 410 t 9x890 kN, S2 hydrolox 110 t 2x580 kN (TWR ~1.45 at
liftoff, not the 2.0 of bp-37389), fairing max-Q 54 kPa. Pessimistic modes: the server's total
dry mass has 4.2 t the stage list does not explain (put on either stage), and S2 live
thrust/Isp telemetry reads 0 for its whole burn.

    python3 tests/test_ascent_starter.py        (pytest also works)
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

from astrokit import flight2d, vehicles  # noqa: E402

SCRIPT = os.path.join(ROOT, "flight_sw", "ascent.py")
EXTRA = vehicles.unexplained_dry_t()


PAYLOADS_T = (0.0, 10.0)             # empty, and a ~10 t compute-station kit (cargo capacity 13.5 t)


def _variants(payload):
    for extra, on in ((0.0, 1), (EXTRA, 0), (EXTRA, 1)):
        for zt in ((), (1,)):
            yield vehicles.starter_lifter(payload_t=payload, extra_dry_t=extra, extra_on=on), zt


def test_blueprint_masses():
    veh = vehicles.starter_lifter()
    assert abs(flight2d.liftoff_mass_t(veh) - 563.23) < 0.01      # 410+110 prop, 41.62 dry, 1.615 fairing
    assert abs(vehicles.SERVER_TOTAL_DRY_T - 47.443) < 0.001 and 4.0 < EXTRA < 4.4
    assert veh["fairing"]["max_q_pa"] == 54000.0


def test_zero_telemetry_option_zeroes_only_the_chosen_stage():
    step = flight2d.load_vm_script(SCRIPT)
    seen = {0: [], 1: []}

    def spy(telem, mem):
        if telem["stage_fuel_t"] > 0.0:      # a dry stage reads 0 regardless
            seen[telem["stage_idx"]].append((telem["max_thrust_kn"], telem["isp_eff_s"]))
        return step(telem, mem)

    flight2d.fly_ascent(spy, vehicles.starter_lifter(), zero_upper_stage_telem=True, **vehicles.STARTER_PAD)
    assert all(f > 0 and i > 0 for f, i in seen[0])
    assert seen[1] and all(f == 0.0 and i == 0.0 for f, i in seen[1])


def test_nominal_reaches_orbit_in_every_variant():
    step = flight2d.load_vm_script(SCRIPT)
    for payload in PAYLOADS_T:
        for veh, zt in _variants(payload):
            r = flight2d.fly_ascent(step, veh, zero_upper_stage_telem=bool(zt), **vehicles.STARTER_PAD)
            assert r["outcome"] == "orbit", (payload, zt, r["outcome"], r["error"])
            assert r["peak_q_pa"] < 40000.0 and r["peak_g"] < 8.0


def test_dispersion_sweep_with_30ms_shear():
    step = flight2d.load_vm_script(SCRIPT)
    cases = flight2d.dispersion_cases(24)
    for payload in PAYLOADS_T:
        for veh, zt in _variants(payload):
            n_ok, res = flight2d.sweep(step, veh, cases, zero_upper_stage_telem=bool(zt),
                                       **dict(vehicles.STARTER_PAD, live_wind_shear_ms=30.0))
            assert n_ok == len(cases), (payload, zt, [r["outcome"] for r in res if r["outcome"] != "orbit"])


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
