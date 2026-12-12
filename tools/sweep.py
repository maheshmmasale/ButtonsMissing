"""Local $0 dispersion sweep:  python3 tools/sweep.py flight_sw/ascent_v1.py --seeds 100 --az 90 --payload 10
Exit 0 only if 100% of seeds reach orbit (gate requirement before a $2,000 HITL run)."""
import argparse, hashlib, json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from groundseg.physics.rk4 import Env, simulate_ascent, starter_lifter  # noqa: E402
from groundseg.vm import load_program  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("program"); ap.add_argument("--seeds", type=int, default=50)
ap.add_argument("--az", type=float, default=90.0); ap.add_argument("--lat", type=float, default=0.05)
ap.add_argument("--elev", type=float, default=22.0); ap.add_argument("--payload", type=float, default=0.0)
ap.add_argument("--shear", type=float, default=0.0, help="live wind shear m/s (also sweeps 0..this)")
ap.add_argument("--target-alt", type=float, default=400000.0); ap.add_argument("--json", action="store_true")
a = ap.parse_args()
src = Path(a.program).read_text()
fails, rows = [], []
for seed in range(a.seeds):
    step = load_program(src, "step")  # fresh module state per run
    shear = a.shear * (seed % 5) / 4.0 if a.shear else 0.0
    env = Env.dispersed(seed, lat_deg=a.lat, elevation_m=a.elev, azimuth_deg=a.az, target_alt_m=a.target_alt,
                        live_wind_shear_ms=shear)
    res = simulate_ascent(step, starter_lifter(a.payload), env)
    rows.append(res)
    if res.outcome != "orbit_achieved":
        fails.append((seed, res.outcome, res.reason, round(res.t, 1)))
ok = len(rows) - len(fails)
summary = {"program_sha": hashlib.sha256(src.encode()).hexdigest()[:16], "seeds": a.seeds, "pass": ok,
           "pass_rate": ok / a.seeds, "payload_t": a.payload, "az": a.az,
           "peak_q_max": round(max(r.peak_q for r in rows)), "peak_g_max": round(max(r.peak_g for r in rows), 2),
           "peri_km_min": round(min(r.peri_m for r in rows) / 1e3, 1) if ok else None,
           "apo_km_max": round(max(r.apo_m for r in rows if r.outcome == "orbit_achieved") / 1e3, 1) if ok else None,
           "prop_left_t_min": round(min((r.prop_left_t for r in rows if r.outcome == "orbit_achieved"), default=0), 2),
           "failures": fails[:10]}
print(json.dumps(summary, indent=None if a.json else 2))
sys.exit(0 if not fails else 1)
