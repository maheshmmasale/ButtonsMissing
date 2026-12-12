"""Peak Python bytecodes per step(), and per flight, for every flight
script in flight_sw/, each flown nominally in its local twin.

    python3 tools/vm_budget.py

The VM's budget is 4,000 ops/step and 12,000,000 ops/flight. Its "op" unit
is not documented; CPython bytecodes executed inside the script are the
closest local proxy (Python line events, which the twins' count_ops reports,
undercount by 3-10x). Keep a margin, and confirm with one HITL run.
"""
import sys, os
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."); sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "tests"))
from astrokit import flight2d as f2, landing2d as l2, reentry2d as r2, docking as dk

def counted(path):
    step = f2.load_vm_script(path)
    fn = step.__code__.co_filename
    stats = {"max": 0, "calls": 0, "total": 0}
    def wrapped(telem, mem):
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
            return step(telem, mem)
        finally:
            sys.settrace(None)
            stats["max"] = max(stats["max"], n[0]); stats["calls"] += 1; stats["total"] += n[0]
    return wrapped, stats

def report(name, stats, outcome):
    print("%-16s %-12s peak %5d bytecodes/step, flight total %8d (limits 4,000 / 12,000,000), %d steps"
          % (name, outcome, stats["max"], stats["total"], stats["calls"]))

import test_landing as TL, test_reentry_docking as TR
sys.path.insert(0, os.path.join(ROOT, "examples")); import ascent2d_demo as demo
v = demo.VEHICLE
veh = f2.build_vehicle(v["stages"], v["fairing"], v["payload_mass_t"])
w, s = counted(os.path.join(ROOT, "flight_sw/ascent.py"))
report("ascent", s, f2.fly_ascent(w, veh, 28.57, 44.96, 400e3)["outcome"])
s1 = dict(v["stages"][0], reusable=True)
w, s = counted(TL.BOOSTER_SW)
report("booster_landing", s, l2.fly_booster_landing(w, s1, 30.0)["outcome"])
w, s = counted(TL.DESCENT_SW)
report("powered_descent", s, l2.fly_powered_descent(w, TL.LANDER, TL.LANDER["propellant_mass_t"], body="moon", payload_t=2.0)["outcome"])
w, s = counted(TR.REENTRY)
report("reentry", s, r2.fly_reentry(w, 8.0, TR.SHIELD)["outcome"])
w, s = counted(TR.DOCKING)
report("docking", s, dk.fly_docking(w)["outcome"])
