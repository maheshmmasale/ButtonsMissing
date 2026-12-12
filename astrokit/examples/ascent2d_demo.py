"""Qualify an ascent locally before paying $2,000 for a HITL flight-stand run.

Flies flight_sw/ascent.py (the exact file you upload) on a StageSpec vehicle
through astrokit.flight2d, the local twin of the server's 0.5 s polar RK4,
with the server's azimuth convention and corridor check.

  python3 examples/ascent2d_demo.py                        # Cape -> leo_return
  python3 examples/ascent2d_demo.py --seeds 30 --shear 52  # dispersions + wind
  python3 examples/ascent2d_demo.py --inc 97.6 --alt 620 --lat 34.7 \\
      --node descending --corridor 150,210                 # sso_polar
  python3 examples/ascent2d_demo.py --plot                 # trajectory table
  python3 examples/ascent2d_demo.py --vehicle starter --seeds 24 --shear 30
      # the real Starter Lifter (astrokit.vehicles) from earth_pacific_sea_alpha

Replace VEHICLE with your design_parametric_vehicle stages, and set N_STAGES
in the flight script to match.
"""
import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

import astrokit as ak  # noqa: E402
from astrokit import flight2d, rocket  # noqa: E402

# A made-up two-stage methalox launcher, inside the /docs/actions limits.
VEHICLE = {
    "stages": [
        {"name": "S1", "propellant": "methalox", "propellant_mass_t": 300.0,
         "engine_count": 9, "thrust_per_engine_kn": 900.0,
         "nozzle_expansion_ratio": 16.0, "reusable": False, "dry_mass_t": 0.0},
        {"name": "S2", "propellant": "methalox", "propellant_mass_t": 60.0,
         "engine_count": 1, "thrust_per_engine_kn": 900.0,
         "nozzle_expansion_ratio": 80.0, "dry_mass_t": 0.0},
    ],
    "fairing": {"diameter_m": 5.0, "length_m": 12.0},
    "payload_mass_t": 10.0,
}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--lat", type=float, default=28.57)
    ap.add_argument("--inc", type=float, default=51.64)
    ap.add_argument("--alt", type=float, default=400.0, help="target km")
    ap.add_argument("--node", default="ascending",
                    choices=["ascending", "descending"])
    ap.add_argument("--corridor", default="35,120",
                    help="spaceport min_az,max_az (deg)")
    ap.add_argument("--elevation", type=float, default=0.0, help="pad m ASL")
    ap.add_argument("--shear", type=float, default=0.0,
                    help="live wind shear m/s (weather)")
    ap.add_argument("--seeds", type=int, default=0,
                    help="also run N dispersion cases")
    ap.add_argument("--script", default=os.path.join(ROOT, "flight_sw",
                                                     "ascent.py"))
    ap.add_argument("--vehicle", choices=["demo", "starter"], default="demo",
                    help="starter = bp_starter_lifter_mk1 at its real pad/azimuth")
    ap.add_argument("--plot", action="store_true",
                    help="print a trajectory table")
    a = ap.parse_args(argv)

    veh = flight2d.build_vehicle(VEHICLE["stages"], VEHICLE["fairing"],
                                 VEHICLE["payload_mass_t"])
    if a.vehicle == "starter":
        from astrokit import vehicles
        veh = vehicles.starter_lifter(extra_dry_t=vehicles.unexplained_dry_t())
        VEHICLE.update(stages=vehicles.STARTER_LIFTER["stages"], payload_mass_t=0.0)
        a.lat, a.alt, a.elevation, a.inc = 0.05, 400.0, 22.0, 2.5
        a.corridor = "0,180"
    lo, hi = (float(x) for x in a.corridor.split(","))
    best = ak.corridor_azimuth(a.lat, lo, hi, a.inc, alt_km=a.alt)
    az = best["az_deg"]
    dvs = rocket.stage_delta_v_ms(VEHICLE["stages"], VEHICLE["payload_mass_t"],
                                  veh["fairing"]["mass_t"])
    print("vehicle: liftoff %.1f t, stage dry %s t, ideal vac dv %s m/s "
          "(total %.0f)" % (flight2d.liftoff_mass_t(veh),
                            [round(s["dry_mass_t"], 2) for s in veh["stages"]],
                            [round(x) for x in dvs], sum(dvs)))
    print("launch_azimuth_deg = %.3f (corridor %g..%g): inclination %.3f, "
          "v_rot %.1f m/s, plane change %.1f m/s"
          % (az, lo, hi, best["inc_achieved_deg"], best["v_rot_ms"],
             best["dv_plane_ms"]))

    step = flight2d.load_vm_script(a.script)
    kw = dict(lat_deg=a.lat, az_deg=az, target_alt_m=a.alt * 1000.0,
              elevation_m=a.elevation, live_wind_shear_ms=a.shear)
    r = flight2d.fly_ascent(step, veh, record_every=20 if a.plot else None,
                            count_ops=True, **kw)
    if a.plot:
        for h in r["history"]:
            print("t=%5.0f alt=%6.1f km vr=%6.0f vt=%6.0f Q=%6.0f g=%4.1f "
                  "thr=%.2f pitch=%6.1f stage=%d fuel=%6.1f t"
                  % (h["t"], h["alt_m"] / 1e3, h["v_radial_ms"],
                     h["v_tangential_ms"], h["dyn_pressure_pa"], h["g_load"],
                     h["throttle"], h["pitch_deg"], h["stage_idx"],
                     h["stage_fuel_t"]))
    print("nominal: %s at t=%.1f s, %.0f x %.0f km (e=%.4f), peak Q %.0f Pa, "
          "peak %.1f g, dv %.0f m/s, propellant %.1f t, ~%d py-lines/step"
          % (r["outcome"], r["t"], r["apoapsis_m"] / 1e3,
             r["periapsis_m"] / 1e3, r["ecc"], r["peak_q_pa"], r["peak_g"],
             r["delta_v_expended_ms"], r["propellant_used_t"],
             r["max_ops_step"]))
    if r["error"]:
        print("script error:", r["error"])
    for w in r["warnings"]:
        print("warning:", w)
    passed = r["outcome"] == "orbit"
    if a.seeds:
        n_ok, res = flight2d.sweep(step, veh,
                                   flight2d.dispersion_cases(a.seeds), **kw)
        bad = {}
        for x in res:
            if x["outcome"] != "orbit":
                bad[x["outcome"]] = bad.get(x["outcome"], 0) + 1
        orb = [x for x in res if x["outcome"] == "orbit"]
        print("dispersions: %d/%d reach orbit%s" % (
            n_ok, a.seeds, (" (fails: %s)" % bad) if bad else ""))
        if orb:
            print("  periapsis %.0f..%.0f km, peak Q <= %.0f Pa, peak g <= "
                  "%.1f" % (min(x["periapsis_m"] for x in orb) / 1e3,
                            max(x["periapsis_m"] for x in orb) / 1e3,
                            max(x["peak_q_pa"] for x in res),
                            max(x["peak_g"] for x in res)))
        passed = passed and n_ok == a.seeds
    print("QUALIFIED" if passed else "NOT QUALIFIED")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
