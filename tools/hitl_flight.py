"""Metered HITL flight qualification ($2,000 per COMPLETED run; never auto-retried).
Requires a 100% local sweep first. Usage:
  source tools/env_from_mcp.sh
  python3 tools/hitl_flight.py flight_sw/ascent_v1.py --az 87.5 --payload 10 --confirm
"""
import argparse, hashlib, json, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from groundseg import store  # noqa: E402
from groundseg.client import SpaceRaceClient  # noqa: E402
from groundseg.config import settings  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("program"); ap.add_argument("--az", type=float, required=True)
ap.add_argument("--payload", type=float, default=0.0); ap.add_argument("--blueprint", default="bp_starter_lifter_mk1")
ap.add_argument("--seed", type=int, default=None); ap.add_argument("--booster", default=None)
ap.add_argument("--confirm", action="store_true", help="actually spend $2,000")
a = ap.parse_args()
src = Path(a.program).read_text()
sha = hashlib.sha256(src.encode()).hexdigest()[:16]
sweep = subprocess.run([sys.executable, str(ROOT / "tools/sweep.py"), a.program, "--seeds", "50", "--az", str(a.az),
                        "--payload", str(a.payload), "--shear", "30", "--json"], capture_output=True, text=True)
print("local sweep:", sweep.stdout.strip()[:300])
if sweep.returncode != 0:
    sys.exit("REFUSING HITL: local sweep is not 100%")
payload = {"blueprint_id": a.blueprint, "phase": "ascent", "launch_azimuth_deg": a.az, "payload_mass_t": a.payload, "script": src}
if a.seed is not None:
    payload["dispersion_seed"] = a.seed
if a.booster:
    payload["booster_script"] = Path(a.booster).read_text()
if not a.confirm:
    sys.exit("dry run OK. Re-run with --confirm to spend $2,000.")
code, res = SpaceRaceClient(source="custom").test_stand_flight(payload)
ok = code == 200 and res.get("outcome") in ("orbit_achieved", "success")
conn = store.connect(settings().db_path)
conn.execute("INSERT INTO qualification_runs (program_sha, kind, params_json, result_json, pass, cost_usd) VALUES (?,?,?,?,?,?)",
             (sha, "hitl_flight", json.dumps({"program_name": Path(a.program).stem, "az": a.az, "payload_t": a.payload}),
              json.dumps(res), int(ok), float(res.get("fee_charged_usd", 0) or 0)))
print(code, json.dumps({k: v for k, v in res.items() if k not in ("telemetry", "booster_telemetry")}, indent=2)[:2500])
