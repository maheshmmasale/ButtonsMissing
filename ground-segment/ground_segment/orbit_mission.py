"""Orbit launch as a durable mission (issue #47; supersedes ~/launch1-prep/launch.py).

Built on missions.py, so the single-writer path (control loop / #6 gate) runs it:
POST /missions {"mission_id", "spec"} with the spec from first_orbit_mission().
Every step is its own directive and batch, verified by its action_receipt; the
launch is also verified by flight_playback outcome=success.

Lessons from the first orbit (flt-38077, tick 1682) and its loss (tick 1766, #24/#45):
  * no launch without a bound, hash-checked site-autonomy (FDIR) program: the
    builder refuses, and assert_fdir_before_launch() re-checks any spec;
  * the ascent program must hash to a HITL-qualified sha12 for the payload flown;
  * refuel amounts come from the blueprint stages and never exceed the tank
    capacity (the live "522 t exceeds 520 t" refusal); buys are rounded up and
    the leftover stays in node inventory;
  * the launch receipt reads "ORBIT ACHIEVED (flt-...)" with no assembly id, so it is
    matched on that text AND the flight_playback evidence for this assembly; every other
    receipt must name the step's specifics (tonnes+commodity, program name, assembly).

CLI (dry run by default; nothing is sent):
  python -m ground_segment.orbit_mission --assembly asm-38246 --ascent astrokit/flight_sw/ascent_starter_0t.py \
      --fdir astrokit/flight_sw/site_fdir_orbital.py --fdir-sha <sha12>
  ... --post http://127.0.0.1:8080   # hand the spec to the ground segment's mission engine (#6 path)
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
from dataclasses import dataclass, field
from typing import Any

from astrokit.rocket import propellant_split

from .missions import launch_step, validate_spec

HOME_SPACEPORT = "earth_pacific_sea_alpha"
DESTINATION = "leo_equatorial"
AZIMUTH_DEG = 87.5          # inc 2.5 deg = the leo_equatorial shell; HITL x2 + live flt-38077 flew this
CORRIDOR = (0.0, 180.0)     # earth_pacific_sea_alpha min/max azimuth
SPOT_CAP_T = 500.0
VM_SOURCE_MAX_B = 24576

# sha256[:12] of ascent programs that reached orbit on the HITL stand, by payload (t).
QUALIFIED_ASCENT: dict[str, float] = {
    "b62521931af0": 0.0,    # HITL 264 x 297 km; live flt-38077 266.8 x 282.5 km
    "6b0e39ecdbef": 10.0,   # HITL 268 x 305 km with 10 t
}

# sha256[:12] of site-autonomy (FDIR) programs that passed the autonomy stand (#45).
# Anything else needs an explicit, hand-asserted --fdir-sha.
QUALIFIED_FDIR: dict[str, str] = {
    "ad14d67d30fd": "astrokit/flight_sw/site_fdir_orbital.py: autonomy stand 4/4 survived (#45, PR #84)",
}

# bp_starter_lifter_mk1 from the cold-recovery snapshot (stages + capacity).
STARTER_STAGES: tuple[tuple[str, float], ...] = (("methalox", 410.0), ("hydrolox", 110.0))
STARTER_CAPACITY_T = 520.0

# /docs/actions field whitelist for the kinds this mission sends (server: deny_unknown_fields).
ACTION_FIELDS: dict[str, tuple[set[str], set[str]]] = {   # kind -> (required, allowed)
    "build_assembly": ({"blueprint_id", "node_id"},
                       {"blueprint_id", "node_id", "use_local_fabrication", "label", "packed", "insured"}),
    "spot_trade": ({"node_id", "commodity", "delta_tonnes"}, {"node_id", "commodity", "delta_tonnes"}),
    "refuel_assembly": ({"assembly_id"}, {"assembly_id", "from_assembly_id", "lox_tonnes", "lh2_tonnes",
                                          "rp1_tonnes", "lch4_tonnes", "xenon_tonnes"}),
    "upload_flight_software": ({"name", "phase", "source"}, {"name", "phase", "source"}),
    "bind_flight_software": ({"assembly_id", "phase", "program_id"}, {"assembly_id", "phase", "program_id"}),
    "upload_site_autonomy": ({"name", "source"}, {"name", "source"}),
    "bind_site_autonomy": ({"assembly_id", "program_id"}, {"assembly_id", "program_id"}),
    "launch_transit": ({"assembly_id", "launch_azimuth_deg"},
                       {"assembly_id", "destination_node", "target_body", "target_lat_deg", "target_lon_deg",
                        "launch_azimuth_deg", "tof_hours", "cargo", "kits", "transfer_mode", "entry_fpa_deg",
                        "weather_override"}),
}


class MissionRefused(ValueError):
    """The mission would be unsafe or invalid; nothing should be sent."""


def sha12(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class WeatherRule:
    """Launch weather gate, enforced by the control loop via require_weather.

    Default = Dan's rule: CLEAR only, lightning < 15 %, shear < 30 m/s, never weather_override.
    Issue #47 proposes allowing caution up to 45 m/s (WEATHER_ISSUE_47); undecided, see the PR.
    """

    allowed: tuple[str, ...] = ("clear",)
    max_shear_ms: float = 30.0
    max_lightning: float = 0.15

    def directive(self) -> str:
        return f"{','.join(self.allowed)};max_shear_ms={self.max_shear_ms:g};max_lightning={self.max_lightning:g}"


WEATHER_DAN = WeatherRule()
WEATHER_ISSUE_47 = WeatherRule(allowed=("clear", "caution"), max_shear_ms=45.0, max_lightning=0.15)


def fuel_plan(stages=STARTER_STAGES, capacity_t: float = STARTER_CAPACITY_T) -> tuple[dict[str, float], dict[str, float]]:
    """(buy_tonnes, refuel_tonnes) per commodity. Refuel is floored to 0.1 t per commodity and
    never sums above capacity_t; buys are whole tonnes >= refuel (leftover stays at the node)."""
    need: dict[str, float] = {}
    for propellant, tonnes in stages:
        for key, t in propellant_split(propellant, tonnes).items():
            com = key[: -len("_tonnes")]
            need[com] = need.get(com, 0.0) + t
    refuel = {c: math.floor(t * 10 + 1e-9) / 10 for c, t in need.items() if t > 0}
    while sum(refuel.values()) > capacity_t + 1e-9:          # only if stages overstate capacity
        big = max(refuel, key=refuel.get)
        refuel[big] = round(refuel[big] - 0.1, 1)
    buy = {c: float(math.ceil(t - 1e-9)) for c, t in refuel.items()}
    for c, t in buy.items():
        if t > SPOT_CAP_T:
            raise MissionRefused(f"{c} buy {t} t > {SPOT_CAP_T} t spot cap; split the trade")
    return buy, refuel


def check_action_fields(action: dict[str, Any]) -> list[str]:
    kind = action.get("kind")
    if kind not in ACTION_FIELDS:
        return [f"unknown kind {kind!r}"]
    required, allowed = ACTION_FIELDS[kind]
    keys = set(action) - {"kind"}
    out = [f"{kind}: unknown field(s) {sorted(keys - allowed)}"] if keys - allowed else []
    if required - keys:
        out.append(f"{kind}: missing {sorted(required - keys)}")
    return out


def assert_fdir_before_launch(spec: dict[str, Any]) -> None:
    """Refuse any spec whose launch is not preceded by a bound site-autonomy program on the
    launching assembly, uploaded from source in the same mission."""
    uploaded: set[str] = set()
    bound: set[tuple[str, str]] = set()
    for step in spec.get("steps", []):
        for a in step.get("actions") or []:
            if a.get("kind") == "upload_site_autonomy":
                uploaded.add(a.get("name", ""))
            elif a.get("kind") == "bind_site_autonomy" and a.get("program_id") in uploaded:
                bound.add((a.get("assembly_id", ""), a["program_id"]))
            elif a.get("kind") == "launch_transit":
                if not any(asm == a.get("assembly_id") for asm, _ in bound):
                    raise MissionRefused(f"launch of {a.get('assembly_id')} without a bound, hash-checked "
                                         "site-autonomy (FDIR) program earlier in the mission (#45)")
                if a.get("weather_override") is not False:
                    raise MissionRefused("launch_transit must carry weather_override: false")


def _step(name: str, actions: list[dict[str, Any]], contains: list[str], **extra: Any) -> dict[str, Any]:
    return {"name": name, "actions": actions, "receipt": {"contains": contains}, **extra}


def build_launcher_mission(blueprint_id: str, label: str = "bm-orbit-2") -> dict[str, Any]:
    """Optional first mission: cash-build a new launcher at the home pad. Its receipt's created_id
    is the assembly id to pass to first_orbit_mission (specs are static)."""
    a = {"kind": "build_assembly", "blueprint_id": blueprint_id, "node_id": HOME_SPACEPORT,
         "use_local_fabrication": False, "label": label}
    return {"name": "build_launcher", "steps": [_step("build", [a], [blueprint_id])]}


def first_orbit_mission(
    *,
    ascent_source: str,
    fdir_source: str | None,
    fdir_sha12: str | None,
    assembly_id: str,
    payload_t: float = 0.0,
    kits: list[str] | None = None,
    weather: WeatherRule = WEATHER_DAN,
    stages=STARTER_STAGES,
    capacity_t: float = STARTER_CAPACITY_T,
    destination: str = DESTINATION,
    azimuth_deg: float = AZIMUTH_DEG,
    qualified: dict[str, float] | None = None,       # another pad's HITL-qualified ascents (launch.SITES)
    corridor: tuple[float, float] = CORRIDOR,
) -> dict[str, Any]:
    """Spec: buy x3 -> refuel -> FDIR upload+bind -> ascent upload+bind -> launch (+flight_playback)."""
    asc = sha12(ascent_source)
    qualified = QUALIFIED_ASCENT if qualified is None else qualified
    if asc not in qualified:
        raise MissionRefused(f"ascent sha12 {asc} is not HITL-qualified (known: {sorted(qualified)})")
    if abs(qualified[asc] - payload_t) > 1e-9:
        raise MissionRefused(f"ascent {asc} was qualified with {qualified[asc]:g} t, not {payload_t:g} t")
    if not fdir_source or not fdir_sha12:
        raise MissionRefused("no site-autonomy (FDIR) program: the next orbit must not fly without one (#45)")
    if sha12(fdir_source) != fdir_sha12:
        raise MissionRefused(f"FDIR program sha12 {sha12(fdir_source)} != asserted {fdir_sha12}")
    for src, what in ((ascent_source, "ascent"), (fdir_source, "FDIR")):
        if len(src.encode("utf-8")) > VM_SOURCE_MAX_B:
            raise MissionRefused(f"{what} source > {VM_SOURCE_MAX_B} B")
    if not corridor[0] <= azimuth_deg <= corridor[1]:
        raise MissionRefused(f"azimuth {azimuth_deg} outside corridor {corridor}")

    buy, refuel = fuel_plan(stages, capacity_t)
    fdir_name, asc_name = f"bm-fdir-{fdir_sha12}", f"bm-ascent-{asc}"
    launch = {"kind": "launch_transit", "assembly_id": assembly_id, "destination_node": destination,
              "launch_azimuth_deg": azimuth_deg, "weather_override": False}
    if kits:
        launch["kits"] = list(kits)

    steps = [
        _step(f"buy_{c}", [{"kind": "spot_trade", "node_id": "earth", "commodity": c, "delta_tonnes": t}], [f"bought {t:.2f}t {c}"])
        for c, t in buy.items()
    ]
    steps += [
        _step("refuel", [{"kind": "refuel_assembly", "assembly_id": assembly_id,
                          **{f"{c}_tonnes": t for c, t in refuel.items()}}], ["refueled", assembly_id]),
        _step("upload_fdir", [{"kind": "upload_site_autonomy", "name": fdir_name, "source": fdir_source}], ["uploaded", f"'{fdir_name}'"]),
        _step("bind_fdir", [{"kind": "bind_site_autonomy", "assembly_id": assembly_id, "program_id": fdir_name}],
              ["bound", f"'{fdir_name}'", assembly_id]),
        _step("upload_ascent", [{"kind": "upload_flight_software", "name": asc_name, "phase": "ascent",
                                 "source": ascent_source}], ["uploaded", f"'{asc_name}'"]),
        _step("bind_ascent", [{"kind": "bind_flight_software", "assembly_id": assembly_id, "phase": "ascent",
                               "program_id": asc_name}], ["bound", f"'{asc_name}'", assembly_id]),
        {**launch_step([launch], assembly_id), "receipt": {"contains": ["ORBIT ACHIEVED (flt-"]}, "require_weather": weather.directive()},
    ]
    spec = {"name": "orbit", "ascent_sha12": asc, "fdir_sha12": fdir_sha12, "steps": steps}
    problems = validate_spec(spec) + [p for s in steps for a in s["actions"] for p in check_action_fields(a)]
    if problems:
        raise MissionRefused("; ".join(problems))
    assert_fdir_before_launch(spec)
    return spec


# ----------------------------------------------------------------------------- CLI
def _show(spec: dict[str, Any]) -> str:
    out = []
    for i, s in enumerate(spec["steps"], 1):
        acts = [{k: (f"<{len(v.encode())} B sha12 {sha12(v)}>" if k == "source" else v) for k, v in a.items()}
                for a in s["actions"]]
        extra = f"  weather={s['require_weather']}" if s.get("require_weather") else ""
        out.append(f"[{i}/{len(spec['steps'])}] {s['name']}{extra}\n    {json.dumps(acts)}")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Orbit launch mission (#47). Dry run unless --post.")
    ap.add_argument("--ascent", required=True)
    ap.add_argument("--fdir", default="")
    ap.add_argument("--fdir-sha", default="")
    ap.add_argument("--assembly", required=True, help="e.g. asm-38246 (Starter Lifter Mk-I #2)")
    ap.add_argument("--payload-t", type=float, default=0.0)
    ap.add_argument("--kit", action="append", default=[])
    ap.add_argument("--weather", choices=("dan", "issue47"), default="dan")
    ap.add_argument("--build-blueprint", default="", help="emit the optional build_launcher mission instead")
    ap.add_argument("--mission-id", default="")
    ap.add_argument("--post", default="", help="ground segment base URL; POST /missions (X-Internal-Key from env)")
    args = ap.parse_args(argv)

    if args.build_blueprint:
        spec = build_launcher_mission(args.build_blueprint)
    else:
        try:
            spec = first_orbit_mission(
                ascent_source=open(args.ascent, encoding="utf-8").read(),
                fdir_source=open(args.fdir, encoding="utf-8").read() if args.fdir else None,
                fdir_sha12=args.fdir_sha or None, assembly_id=args.assembly, payload_t=args.payload_t,
                kits=args.kit or None, weather=WEATHER_ISSUE_47 if args.weather == "issue47" else WEATHER_DAN)
        except MissionRefused as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 2
    mission_id = args.mission_id or f"orbit-{spec.get('ascent_sha12', 'build')}-{spec.get('fdir_sha12', '')}".rstrip("-")
    print(f"mission_id {mission_id}\n{_show(spec)}")
    if not args.post:
        print("\nDRY RUN: nothing sent. --post <ground-segment URL> hands it to the mission engine (#6 path).")
        return 0
    import httpx

    r = httpx.post(args.post.rstrip("/") + "/missions", json={"mission_id": mission_id, "spec": spec},
                   headers={"X-Internal-Key": os.environ.get("INTERNAL_API_KEY", "")}, timeout=10)
    print(r.status_code, r.text[:500])
    return 0 if r.is_success else 1


if __name__ == "__main__":
    raise SystemExit(main())
