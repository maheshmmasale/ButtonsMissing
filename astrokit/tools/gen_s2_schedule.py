#!/usr/bin/env python3
"""Generate the open-loop upper-stage pitch schedule (S2_T / S2_P) for flight_sw/ascent.py.

The upper stage of ascent.py flies a table, not a live guidance law (HITL #5:
the closed-loop law in flight_sw/ascent_peg.py behaved in the twin but not on
the server). This tool flies that reference law in the twin on YOUR vehicle and
prints the schedule to paste over S2_T / S2_P in ascent.py (or writes a
ready-to-upload script with --out).

    python3 tools/gen_s2_schedule.py                       # examples/ascent2d_demo VEHICLE, equatorial pad
    python3 tools/gen_s2_schedule.py --vehicle my.json --lat 0.05 --az 87.5 --elevation 22 \
        --shear 7.12 --dry 21.5,8.5 --out /tmp/ascent_my.py

my.json: {"stages": [...StageSpec dicts...], "fairing": {...}, "payload_mass_t": 10}
Re-run whenever stages, propellant, payload or the launch pad change, then check the
result with `python3 examples/ascent2d_demo.py --script <out> --seeds 24`.
"""
import argparse
import copy
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "examples"))

from astrokit import flight2d  # noqa: E402

PEG = os.path.join(ROOT, "flight_sw", "ascent_peg.py")
TARGET = os.path.join(ROOT, "flight_sw", "ascent.py")
STEP_S = 10.0


def generate(vehicle, step_s=STEP_S, **fly_kw):
    """(S2_T, S2_P, S2_V, result) for a built vehicle: fly ascent_peg.py in the twin and
    sample the last stage's commanded pitch every step_s seconds from separation."""
    step = flight2d.load_vm_script(PEG)
    r = flight2d.fly_ascent(step, vehicle, record_every=1, **fly_kw)
    if r["outcome"] != "orbit":
        raise SystemExit("reference law did not reach orbit on this vehicle: %s" % r["outcome"])
    hist = r["history"]
    last = len(vehicle["stages"]) - 1
    i0 = next(i for i, h in enumerate(hist) if h["stage_idx"] == last)
    t0 = hist[i0]["t"]
    tab = [(round(h["t"] - t0, 1), h["pitch_deg"], h["v_radial_ms"]) for h in hist[i0:]]
    ts, ps, vs = [], [], []
    k = 0.0
    for t, p, v in tab:
        if t >= k - 1e-9:
            ts.append(k)
            ps.append(round(p, 2))
            vs.append(round(v, 1))
            k += step_s
    if len(ps) >= 3:                        # the last samples sit on the burnout transient
        ps[-1] = ps[-2] = ps[-3]
    return ts, ps, vs, r


def render_script(src, ts, ps, vs):
    """Replace the S2_T / S2_P / S2_V lines of ascent.py source."""
    for name, vals, fmt in (("S2_T", ts, "%.1f"), ("S2_P", ps, "%.2f"), ("S2_V", vs, "%.0f")):
        line = name + " = [" + ", ".join(fmt % x for x in vals) + "]"
        src, n = re.subn(r"^%s = \[.*\]$" % name, lambda m: line, src, flags=re.M)
        if n != 1:
            raise ValueError("%s not found exactly once" % name)
    return src


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--vehicle", help="json with stages/fairing/payload_mass_t (default: demo VEHICLE)")
    ap.add_argument("--starter", type=float, metavar="PAYLOAD_T",
                    help="use the Starter Lifter (astrokit.vehicles) with this payload instead")
    ap.add_argument("--lat", type=float, default=0.05)
    ap.add_argument("--az", type=float, default=87.5)
    ap.add_argument("--elevation", type=float, default=22.0)
    ap.add_argument("--shear", type=float, default=7.12)
    ap.add_argument("--target", type=float, default=280.0, help="km, the reference law's orbit")
    ap.add_argument("--dry", help="comma-separated stage dry masses in t, e.g. 21.5,8.5 (default: twin floor model)")
    ap.add_argument("--out", help="write the full script with the new table here")
    a = ap.parse_args(argv)
    if a.starter is not None:
        from astrokit import vehicles
        veh = vehicles.starter_lifter(payload_t=a.starter)
        a.lat, a.az, a.elevation, a.shear = (vehicles.STARTER_PAD[k] for k in (
            "lat_deg", "az_deg", "elevation_m", "live_wind_shear_ms"))
    else:
        if a.vehicle:
            spec = json.load(open(a.vehicle))
        else:
            from ascent2d_demo import VEHICLE as spec
        veh = flight2d.build_vehicle(copy.deepcopy(spec["stages"]), spec.get("fairing"),
                                     spec.get("payload_mass_t", 0.0))
    if a.dry:
        for st, m in zip(veh["stages"], a.dry.split(",")):
            st["dry_mass_t"] = float(m)
    ts, ps, vs, r = generate(veh, lat_deg=a.lat, az_deg=a.az, elevation_m=a.elevation,
                         live_wind_shear_ms=a.shear, target_alt_m=a.target * 1000.0)
    print("reference law: %s, %.0f x %.0f km, burn %.1f s" % (
        r["outcome"], r["apoapsis_m"] / 1e3, r["periapsis_m"] / 1e3, r["t"]))
    print("S2_T = [" + ", ".join("%.1f" % x for x in ts) + "]")
    print("S2_P = [" + ", ".join("%.2f" % x for x in ps) + "]")
    print("S2_V = [" + ", ".join("%.0f" % x for x in vs) + "]")
    if a.out:
        with open(a.out, "w") as fh:
            fh.write(render_script(open(TARGET).read(), ts, ps, vs))
        print("wrote", a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
