import math
from pathlib import Path

from groundseg import store
from groundseg.gate import Gate
from groundseg.physics.astro import apsides, evaluate_earth_azimuth, hohmann_dv
from groundseg.physics.lambert import lambert
from groundseg.physics.rk4 import Env, simulate_ascent, starter_lifter
from groundseg.vm import lint_vm_source, load_program

ROOT = Path(__file__).resolve().parents[1]


def test_azimuth_golden_cape_canaveral():
    assert evaluate_earth_azimuth(28.57, 35.0, 120.0, 51.64) == (45.0, 288.83, 3.95)


def test_visviva_circular():
    mu, R = 3.986004418e14, 6_371_000.0
    r = R + 400_000.0
    apo, peri, e = apsides(r, R, mu, 0.0, math.sqrt(mu / r))
    assert e < 1e-9 and abs(apo - 400_000) < 1 and abs(peri - 400_000) < 1


def test_lambert_matches_hohmann_like_transfer():
    mu = 398600.4418
    a = (6778.0 + 42164.0) / 2
    tof = math.pi * math.sqrt(a ** 3 / mu)
    r2 = (42164.0 * math.cos(math.radians(179)), 42164.0 * math.sin(math.radians(179)), 0.0)
    v1, _ = lambert((6778.0, 0.0, 0.0), r2, tof, mu)
    assert abs(math.hypot(*v1) - math.sqrt(mu * (2 / 6778.0 - 1 / a))) < 1e-3
    dv1, dv2, tof_h = hohmann_dv(mu, 6778.0, 42164.0)   # LEO -> GEO
    assert 2390 < dv1 < 2405 and 1450 < dv2 < 1465 and 5.2 < tof_h < 5.4


def test_lint_rejects_forbidden_syntax():
    assert lint_vm_source("def step(telem, mem):\n    return {} if telem is None else {}\n")
    assert lint_vm_source("def step(telem, mem):\n    try:\n        pass\n    except Exception:\n        pass\n")
    for f, entry in [("ascent_v1.py", "step"), ("site_fdir_v1.py", "step_site"), ("booster_landing_v0.py", "step")]:
        assert lint_vm_source((ROOT / "flight_sw" / f).read_text(), entry) == []


def test_ascent_v1_reaches_orbit_from_home_pad():
    src = (ROOT / "flight_sw/ascent_v1.py").read_text()
    for seed in range(5):
        res = simulate_ascent(load_program(src), starter_lifter(13.5),
                              Env.dispersed(seed, azimuth_deg=87.5, live_wind_shear_ms=40.0))
        assert res.outcome == "orbit_achieved", res.reason
        assert res.peak_q < 0.75 * 54_000


def test_ingest_idempotent(tmp_path):
    conn = store.connect(str(tmp_path / "t.db"))
    pkt = {"seq": 5, "tick": 9, "kind": "action_receipt", "data": {"ok": True, "summary": "x", "created_id": "a"}}
    store.persist_packet(conn, 1, pkt); store.persist_packet(conn, 1, pkt)
    assert conn.execute("SELECT COUNT(*) FROM stream_packets").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 1
    assert store.get_cursor(conn) == (1, 5)


def test_gate_rejects_unknown_fields_and_bad_azimuth(tmp_path):
    g = Gate(store.connect(str(tmp_path / "g.db")),
             world={"spaceport": {"min_azimuth_deg": 0, "max_azimuth_deg": 180, "weather": {"clearance": "clear"}},
                    "cash_usd": 4e6})
    v = g.evaluate({"actions": [{"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 10, "bogus": 1}]})
    assert v.status == "rejected" and "unknown fields" in v.reasons[0]
    v = g.evaluate({"actions": [{"kind": "launch_transit", "assembly_id": "a", "destination_node": "leo_equatorial",
                                 "launch_azimuth_deg": 200.0}]})
    assert v.status == "rejected"
    v = g.evaluate({"mission_id": "m1", "step": "s", "target_tick": 7,
                    "actions": [{"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 10}]})
    assert v.status == "approved" and v.idempotency_key == "bm:m1:s:t7"
