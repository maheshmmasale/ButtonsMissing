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
    "422c9f3efeac": 11.6,   # ascent_starter_11_6t.py: HITL 264.9 x 304.3 km with 11.6 t, 16.1 t left (#107)
}

# Payload (deployed assembly) step_site programs, by sha256[:12].
QUALIFIED_PAYLOAD_FDIR: dict[str, str] = {
    "2fcedd98933f": "astrokit/flight_sw/site_payload_leo.py: payload step_site for the LEO power-beaming kit (#107)",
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
    "register_blueprint": ({"name", "frame", "modules"}, {"name", "frame", "modules"}),
    "deploy_kit": ({"kit_id"}, {"kit_id", "label"}),
    "set_policy": ({"assembly_id"}, {"assembly_id", "duty_cycle", "recipe", "extract_target", "priority", "enabled",
                                     "power_beam_target_node", "power_beam_target_company"}),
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
# Ryan's launch_decision gate (lightning <= 0.10) is stricter than Dan's 0.15: the payload mission defaults to it.
# The control loop holds at >= the limit, so 0.10 here means lightning < 10 % (marginally stricter than <= 0.10).
WEATHER_RYAN = WeatherRule(allowed=("clear",), max_shear_ms=30.0, max_lightning=0.10)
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
) -> dict[str, Any]:
    """Spec: buy x3 -> refuel -> FDIR upload+bind -> ascent upload+bind -> launch (+flight_playback)."""
    asc = sha12(ascent_source)
    if asc not in QUALIFIED_ASCENT:
        raise MissionRefused(f"ascent sha12 {asc} is not HITL-qualified (known: {sorted(QUALIFIED_ASCENT)})")
    if abs(QUALIFIED_ASCENT[asc] - payload_t) > 1e-9:
        raise MissionRefused(f"ascent {asc} was qualified with {QUALIFIED_ASCENT[asc]:g} t, not {payload_t:g} t")
    if not fdir_source or not fdir_sha12:
        raise MissionRefused("no site-autonomy (FDIR) program: the next orbit must not fly without one (#45)")
    if sha12(fdir_source) != fdir_sha12:
        raise MissionRefused(f"FDIR program sha12 {sha12(fdir_source)} != asserted {fdir_sha12}")
    for src, what in ((ascent_source, "ascent"), (fdir_source, "FDIR")):
        if len(src.encode("utf-8")) > VM_SOURCE_MAX_B:
            raise MissionRefused(f"{what} source > {VM_SOURCE_MAX_B} B")
    if not CORRIDOR[0] <= azimuth_deg <= CORRIDOR[1]:
        raise MissionRefused(f"azimuth {azimuth_deg} outside corridor {CORRIDOR}")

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


# ----------------------------------------------------------------------------- payload mission (#107, option A)
PAYLOAD_MISSION_NAME = "orbit-payload"
# Suffix on the program names this mission uploads. The same sources were uploaded once already (receipts seq 4568,
# 4574); what the server does with a second upload under an existing name is not documented, so upload under a new one.
PROGRAM_REV = "-r2"
VEHICLE_FDIR_FOR_PAYLOAD = "ad14d67d30fd"   # must already be bound to the launcher (steps 1-6 done live)


@dataclass(frozen=True)
class PowerKit:
    """Earth-buildable LEO power kit: packed at the pad, flown in launch_transit.kits, deployed in orbit.

    v1 (2 x solar_power_transmitter) was refused at kit_build, receipt seq 4362: the transmitter has an
    off-Earth BOM and needs a Vacuum Orbital Shipyard. These modules have no off-Earth BOM (catalog
    fab_rare/semiconductors/pgms/thorium all 0). 11.0 t (3.0 + 4 x 0.85 + 2 x 1.8 + 1.0), 7 of 8 slots,
    480 kW generation vs 17.5 kW draw, 63 kW heat vs 186 kW reject. mass_t is the qualified ascent ceiling.
    """

    blueprint_name: str = "bm-power-leo-2b"   # fresh names for every new flight: -2 / kit-2 / power-2 flew at tick 4367
    frame: str = "frame_orbital"
    modules: tuple[str, ...] = ("solar_array", "solar_array", "solar_array", "solar_array",
                                "power_beamer", "power_beamer", "radiator")
    label: str = "bm-power-kit-3"          # stored and accepted as kit_id (/docs/actions build_assembly packed)
    deploy_label: str = "bm-power-3"
    mass_t: float = 11.6
    duty_cycle: float = 1.0
    beam_target: str = ""                  # optional power_beam_target_node (the docs don't require it)


def payload_mission(
    *,
    assembly_id: str,
    ascent_source: str,
    payload_fdir_source: str,
    kit: PowerKit = PowerKit(),
    weather: WeatherRule = WEATHER_RYAN,
    destination: str = DESTINATION,
    azimuth_deg: float = AZIMUTH_DEG,
) -> dict[str, Any]:
    """The 9-step payload sequence for the central writer, starting from the live state where fuel
    (519.9 t) and the vehicle FDIR (ad14d67d30fd) are already on the launcher (receipts 2833-2843).

    Every step needs a named per-step approval (missions.py `approval`) and its own receipt; {BP} and
    {DEPLOYED} are captured from the kit_blueprint / kit_deploy receipts and filled in by the engine.
    """
    asc, pay = sha12(ascent_source), sha12(payload_fdir_source)
    if QUALIFIED_ASCENT.get(asc) != kit.mass_t:
        raise MissionRefused(f"ascent sha12 {asc} is not HITL-qualified for {kit.mass_t:g} t")
    if pay not in QUALIFIED_PAYLOAD_FDIR:
        raise MissionRefused(f"payload FDIR sha12 {pay} is not in QUALIFIED_PAYLOAD_FDIR")
    if not CORRIDOR[0] <= azimuth_deg <= CORRIDOR[1]:
        raise MissionRefused(f"azimuth {azimuth_deg} outside corridor {CORRIDOR}")
    asc_name, pay_name = f"bm-ascent-{asc}{PROGRAM_REV}", f"bm-payload-{pay}{PROGRAM_REV}"
    policy = {"kind": "set_policy", "assembly_id": "{DEPLOYED}", "enabled": True, "duty_cycle": kit.duty_cycle}
    if kit.beam_target:
        policy["power_beam_target_node"] = kit.beam_target
    launch = {"kind": "launch_transit", "assembly_id": assembly_id, "destination_node": destination,
              "launch_azimuth_deg": azimuth_deg, "weather_override": False, "kits": [kit.label]}
    ok = {"approval": True}
    steps = [
        _step("kit_blueprint", [{"kind": "register_blueprint", "name": kit.blueprint_name, "frame": kit.frame,
                                 "modules": list(kit.modules)}], [kit.blueprint_name],
              capture={"var": "BP", "prefix": "bp"}, **ok),
        _step("kit_build", [{"kind": "build_assembly", "blueprint_id": "{BP}", "node_id": HOME_SPACEPORT,
                             "use_local_fabrication": False, "label": kit.label, "packed": True, "insured": True}],
              [kit.label], **ok),
        _step("upload_ascent", [{"kind": "upload_flight_software", "name": asc_name, "phase": "ascent",
                                 "source": ascent_source}], ["uploaded", f"'{asc_name}'"], **ok),
        _step("bind_ascent", [{"kind": "bind_flight_software", "assembly_id": assembly_id, "phase": "ascent",
                               "program_id": asc_name}], ["bound", f"'{asc_name}'", assembly_id], **ok),
        # Uploaded BEFORE launch (no assembly needed) so only the bind remains after deploy: shortest
        # no-FDIR window for the new orbital asset (flight-1 lesson, #24/#45).
        _step("upload_payload_fdir", [{"kind": "upload_site_autonomy", "name": pay_name, "source": payload_fdir_source}],
              ["uploaded", f"'{pay_name}'"], **ok),
        {**launch_step([launch], assembly_id), "receipt": {"contains": ["ORBIT ACHIEVED (flt-"]},
         "require_weather": weather.directive(), "preapprove": ["kit_deploy", "bind_payload_fdir"], **ok},
        # Real receipt, seq 5125: "deployed kit kit-42445 as 'bm-power-2' (asm-42455) at leo_freeflyer". It names the kit id
        # and the deploy label, never the kit label, so the step is verified on the deploy label (#128).
        _step("kit_deploy", [{"kind": "deploy_kit", "kit_id": kit.label, "label": kit.deploy_label}],
              ["deployed kit", f"'{kit.deploy_label}'"],
              capture={"var": "DEPLOYED", "prefix": "asm", "new_assembly": True}, receipt_timeout_ticks=240,
              fail_hint=("the kit may need unloading to node inventory first: deploy_kit unpacks a stowed kit at its "
                         "current node, and whether a kit carried by the lifter counts is unverified; read the receipt "
                         "text, unload/transfer the kit, then unblock"), **ok),
        _step("bind_payload_fdir", [{"kind": "bind_site_autonomy", "assembly_id": "{DEPLOYED}", "program_id": pay_name}],
              ["bound", f"'{pay_name}'", "{DEPLOYED}"], receipt_timeout_ticks=240, **ok),
        _step("payload_policy", [policy], ["{DEPLOYED}"], receipt_timeout_ticks=240, **ok),
    ]
    # Identifiers that make a server refusal (ok:false) attributable to the step, so it BLOCKS with the
    # summary at once instead of timing out as "outcome unknown" (#121; live seq 4362 named the blueprint).
    refusal = {
        "kit_blueprint": [f"'{kit.blueprint_name}'"],
        "kit_build": [f"'{kit.blueprint_name}'", kit.label, "{BP}"],
        "upload_ascent": [f"'{asc_name}'"],
        "bind_ascent": [f"'{asc_name}'"],
        "upload_payload_fdir": [f"'{pay_name}'"],
        "launch": [assembly_id, kit.label],
        "kit_deploy": [kit.label, kit.deploy_label],
        "bind_payload_fdir": [f"'{pay_name}'", "{DEPLOYED}"],
        "payload_policy": ["{DEPLOYED}"],
    }
    for st in steps:
        st["refusal_contains"] = refusal[st["name"]]
    spec = {"name": PAYLOAD_MISSION_NAME, "assembly_id": assembly_id, "kit_label": kit.label, "ascent_sha12": asc, "payload_fdir_sha12": pay,
            "seeded": {"vehicle_fdir_sha12": VEHICLE_FDIR_FOR_PAYLOAD, "min_fuel_t": 519.0,
                       "note": "steps 1-6 (buy x3, refuel, vehicle FDIR upload+bind) done live, receipts 2833-2843"},
            "steps": steps}
    problems = check_payload_spec(spec)
    if problems:
        raise MissionRefused("; ".join(problems))
    return spec


def check_payload_spec(spec: dict[str, Any]) -> list[str]:
    """Server-side guard for any POSTed orbit-payload spec (the API runs this before creating it):
    qualified hashes from the SOURCES themselves, order, approvals, weather, fields."""
    problems: list[str] = list(validate_spec(spec))
    steps = spec.get("steps") or []
    names = [s.get("name") for s in steps]
    want = ["kit_blueprint", "kit_build", "upload_ascent", "bind_ascent", "upload_payload_fdir", "launch",
            "kit_deploy", "bind_payload_fdir", "payload_policy"]
    if names != want:
        return problems + [f"steps must be exactly {want}, got {names}"]
    by = {s["name"]: s for s in steps}
    for s in steps:
        if s.get("approval") is not True:
            problems.append(f"step {s['name']} must require a per-step human approval")
        if len(s.get("actions") or []) != 1:
            problems.append(f"step {s['name']} must send exactly one action")
        problems += [f"{s['name']}: {p}" for a in s.get("actions") or [] for p in check_action_fields(a)]
    if problems:
        return problems
    asm = spec.get("assembly_id")
    up = by["upload_ascent"]["actions"][0]
    kit_label = by["kit_build"]["actions"][0].get("label")
    asc = sha12(up.get("source", ""))
    if asc not in QUALIFIED_ASCENT or abs(QUALIFIED_ASCENT[asc] - 11.6) > 1e-9:
        problems.append(f"ascent source sha12 {asc} is not HITL-qualified for the 11.6 t kit")
    if up.get("name") != f"bm-ascent-{asc}{PROGRAM_REV}":
        problems.append("ascent program name must carry its sha12")
    pay_src = by["upload_payload_fdir"]["actions"][0].get("source", "")
    if sha12(pay_src) not in QUALIFIED_PAYLOAD_FDIR:
        problems.append(f"payload FDIR source sha12 {sha12(pay_src)} is not qualified")
    if len(up.get("source", "").encode()) > VM_SOURCE_MAX_B or len(pay_src.encode()) > VM_SOURCE_MAX_B:
        problems.append(f"a program source is > {VM_SOURCE_MAX_B} B")
    b = by["kit_build"]["actions"][0]
    if not (b.get("packed") is True and b.get("insured") is True and b.get("blueprint_id") == "{BP}"):
        problems.append("kit_build must be packed+insured and use the captured {BP}")
    la = by["launch"]["actions"][0]
    if la.get("weather_override") is not False or la.get("assembly_id") != asm or la.get("kits") != [kit_label]:
        problems.append("launch must be the launcher, carry exactly the built kit, and weather_override false")
    if not str(by["launch"].get("require_weather", "")).startswith("clear;") or "max_lightning" not in by["launch"]["require_weather"]:
        problems.append("launch must be weather-gated (clear + shear + lightning limits)")
    if ((by["launch"].get("evidence") or {}).get("match") or {}).get("assembly_id") != asm:
        problems.append(f"launch evidence must be a flight_playback of {asm} itself")
    if by["launch"].get("preapprove") not in (None, ["kit_deploy", "bind_payload_fdir"]):
        problems.append("launch may only pre-approve the post-orbit chain kit_deploy + bind_payload_fdir")
    ev = by["launch"].get("evidence") or {}
    if ev.get("kind") != "flight_playback" or ev.get("success") != {"outcome": "success"}:
        problems.append("launch must be verified by flight_playback outcome=success")
    if by["bind_ascent"]["actions"][0].get("assembly_id") != asm:
        problems.append("ascent must be bound to the launcher")
    if by["kit_deploy"]["actions"][0].get("kit_id") != kit_label:
        problems.append("kit_deploy must deploy the built kit")
    if by["bind_payload_fdir"]["actions"][0].get("assembly_id") != "{DEPLOYED}" or \
            by["payload_policy"]["actions"][0].get("assembly_id") != "{DEPLOYED}":
        problems.append("payload FDIR bind and set_policy must target the captured {DEPLOYED} assembly")
    if (by["kit_deploy"].get("capture") or {}).get("new_assembly") is not True:
        problems.append("kit_deploy must capture DEPLOYED as a NEW assembly (never the launcher or a pre-existing one)")
    for st in steps:
        if not st.get("refusal_contains"):
            problems.append(f"step {st['name']} needs refusal_contains so a server refusal blocks with its summary (#121)")
    if (by["kit_blueprint"].get("capture") or {}).get("var") != "BP" or (by["kit_deploy"].get("capture") or {}).get("var") != "DEPLOYED":
        problems.append("kit_blueprint must capture BP and kit_deploy must capture DEPLOYED")
    return problems


def check_payload_preconditions(store: Any, spec: dict[str, Any]) -> list[str]:
    """Steps 1-6 really done: the vehicle FDIR bind receipt is in the ledger and the launcher is fueled."""
    asm = spec.get("assembly_id", "")
    from .gate import fresh_pulse

    name = f"'bm-fdir-{VEHICLE_FDIR_FOR_PAYLOAD}'"
    rows = store._fetchall("SELECT summary FROM action_receipts WHERE ok = 1 AND summary LIKE ? "
                           "ORDER BY stream_epoch DESC, seq DESC", ("bound Edge Site Autonomy %",))
    # A recorder restart may change epoch. Only the newest binding for this exact ID counts.
    binding = next((r["summary"] for r in rows if r["summary"].split(" to ")[-1].split(" ")[0] == asm), "")
    problems = []
    if name not in binding:
        problems.append(f"no ok receipt binding {name} to {asm} as latest vehicle autonomy")
    telem = fresh_pulse(store, store.get_cursor()["stream_epoch"]) or {}
    if not telem:
        problems.append("Missing or stale telemetry")
    a = next((x for x in telem.get("assemblies", []) if x.get("assembly_id") == asm), {})
    if not 519.0 <= float(a.get("fuel_t") or 0) <= STARTER_CAPACITY_T:
        problems.append(f"{asm} fuel outside the reviewed range")
    if a.get("node_id") != HOME_SPACEPORT or a.get("has_fault") or a.get("in_transit") or a.get("health") != 1:
        problems.append("Vehicle not healthy and idle at the home site")
    return problems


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
    ap.add_argument("--ascent", default="", help="ascent program (required; for --payload-kit the 11.6 t script)")
    ap.add_argument("--payload-kit", choices=("power",), default="",
                    help="launch 2: the 9-step power-beaming kit mission for the central writer (#107, option A)")
    ap.add_argument("--payload-fdir", default="", help="payload step_site program (site_payload_leo.py)")
    ap.add_argument("--weather-lightning", type=float, default=None, help="payload mission lightning limit (default 0.10)")
    ap.add_argument("--beam-target", default="", help="optional set_policy power_beam_target_node (unverified)")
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

    if args.payload_kit:
        if not args.ascent or not args.payload_fdir:
            print("REFUSED: --payload-kit needs --ascent and --payload-fdir", file=sys.stderr)
            return 2
        weather = WEATHER_RYAN if args.weather_lightning is None else WeatherRule(("clear",), 30.0, args.weather_lightning)
        try:
            spec = payload_mission(assembly_id=args.assembly, ascent_source=open(args.ascent, encoding="utf-8").read(),
                                   payload_fdir_source=open(args.payload_fdir, encoding="utf-8").read(),
                                   kit=PowerKit(beam_target=args.beam_target), weather=weather)
        except MissionRefused as exc:
            print(f"REFUSED: {exc}", file=sys.stderr)
            return 2
    elif not args.ascent:
        print("REFUSED: --ascent is required", file=sys.stderr)
        return 2
    elif args.build_blueprint:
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
    mission_id = args.mission_id or (
        f"payload-{args.assembly}-{spec['kit_label']}-{spec['ascent_sha12']}-{spec['payload_fdir_sha12']}" if args.payload_kit
        else f"orbit-{spec.get('ascent_sha12', 'build')}-{spec.get('fdir_sha12', '')}".rstrip("-"))
    print(f"mission_id {mission_id}\n{_show(spec)}")
    if not args.post:
        print("\nDRY RUN: nothing sent. --post <ground-segment URL> hands it to the mission engine (#6 path).")
        return 0
    import httpx

    headers = {"X-Internal-Key": os.environ.get("INTERNAL_API_KEY", "")}
    if os.environ.get("SWARM_WRITE_KEY") and os.environ.get("APPROVER"):   # launch missions need a named approval
        headers.update({"X-Swarm-Write-Key": os.environ["SWARM_WRITE_KEY"], "X-Approver": os.environ["APPROVER"]})
    r = httpx.post(args.post.rstrip("/") + "/missions", json={"mission_id": mission_id, "spec": spec},
                   headers=headers, timeout=10)
    print(r.status_code, r.text[:500])
    return 0 if r.is_success else 1


if __name__ == "__main__":
    raise SystemExit(main())
