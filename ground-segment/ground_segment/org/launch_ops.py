"""Launch planning for the org loop: pick a vehicle and build the next mission spec.

Flight programs are packaged under org/flight_sw/ (astrokit/flight_sw is not in the image).
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from .. import orbit_mission as om
from ..missions import validate_spec
from ..orbit_mission import (HOME_SPACEPORT, QUALIFIED_ASCENT, QUALIFIED_PAYLOAD_FDIR, STARTER_CAPACITY_T,
                             VEHICLE_FDIR_FOR_PAYLOAD, MissionRefused, sha12)
from . import constants as k

ASCENT_PAYLOAD = "ascent_starter_11_6t.py"
ASCENT_EMPTY = "ascent_starter_0t.py"
VEHICLE_FDIR = "site_fdir_orbital.py"
PAYLOAD_FDIR = "site_payload_leo.py"

_DIR = Path(__file__).resolve().parent / "flight_sw"
MIN_FUEL_T = 519.0
MAX_LAUNCHERS = int(os.getenv("ORG_MAX_LAUNCHERS", "1"))   # launchers the org may buy on its own (hard cap, besides the cash guard)


def launcher_label(n: int) -> str:
    return f"bm-org-lifter-{n}"


def launcher_spec(label: str) -> dict[str, Any]:
    """Buy one Starter Lifter at the home pad.

    The server's receipt reads "built '<label>' (asm-N) at <site> for $<cost>" (our receipts seq 2231, 5091, 5156):
    it never names the blueprint, so the step is verified on the quoted label (#128).
    """
    a = {"kind": "build_assembly", "blueprint_id": k.LAUNCHER_BLUEPRINT, "node_id": HOME_SPACEPORT,
         "use_local_fabrication": False, "label": label}
    return {"name": "org-build-launcher",
            "steps": [om._step("build", [a], ["built", f"'{label}'"], refusal_contains=[k.LAUNCHER_BLUEPRINT, label])]}


def source(name: str) -> str:
    return (_DIR / name).read_text(encoding="utf-8")


def fuelled(asm: dict) -> bool:
    f = asm.get("fuel_t")
    return f is not None and MIN_FUEL_T <= float(f) <= STARTER_CAPACITY_T


def pick_vehicle(assemblies: list[dict]) -> dict | None:
    ready = [a for a in assemblies
             if a.get("node_id") == HOME_SPACEPORT and not a.get("in_transit") and not a.get("has_fault")
             and a.get("health") is not None and a.get("health") == 1]
    return next((a for a in ready if fuelled(a)), ready[0] if ready else None)


def probe_spec() -> dict[str, Any]:
    """The payload mission we would send, for a placeholder vehicle. Used read-only to ask the ground segment
    whether it accepts this template before any money is spent on a launcher or fuel."""
    return om.payload_mission(assembly_id="asm-org-probe", ascent_source=source(ASCENT_PAYLOAD),
                              payload_fdir_source=source(PAYLOAD_FDIR))


def _slug(assembly_id: str) -> str:
    return re.sub(r"[^a-z0-9-]", "-", str(assembly_id).lower())


def _result(ok: bool, reason: str, stage: str = "", assembly_id: str = "", mission_id: str = "",
            spec: dict | None = None, cost_usd: float = 0.0) -> dict[str, Any]:
    return {"ok": ok, "reason": reason, "stage": stage, "assembly_id": assembly_id,
            "mission_id": mission_id, "spec": spec, "cost_usd": cost_usd}


def _check_programs() -> str:
    try:
        if sha12(source(VEHICLE_FDIR)) != VEHICLE_FDIR_FOR_PAYLOAD:
            return "vehicle FDIR program does not match the qualified hash"
        if QUALIFIED_ASCENT.get(sha12(source(ASCENT_PAYLOAD))) != 11.6:
            return "payload ascent program is not qualified for 11.6 t"
        if sha12(source(PAYLOAD_FDIR)) not in QUALIFIED_PAYLOAD_FDIR:
            return "payload FDIR program is not qualified"
    except OSError as exc:
        return f"flight program missing: {exc}"
    return ""


def plan(assemblies: list[dict], cash: float | None = None, launchers_bought: int = 0,
         max_launchers: int | None = None) -> dict[str, Any]:
    """Next stage of a launch campaign: vehicle (buy a launcher) -> prep (fuel, bind FDIR) -> payload (kit, launch, deploy)."""
    bad = _check_programs()
    if bad:
        return _result(False, bad)
    limit = MAX_LAUNCHERS if max_launchers is None else max_launchers
    asm = pick_vehicle(assemblies)
    if asm is None:
        if any(a.get("node_id") == HOME_SPACEPORT for a in assemblies):
            return _result(False, "a vehicle is at the home pad but is not healthy and idle: needs a human")
        if launchers_bought >= limit:
            return _result(False, f"no vehicle at the home pad and the launcher limit ({limit}) is used")
        n = launchers_bought + 1
        spec = launcher_spec(launcher_label(n))
        problems = validate_spec(spec) + [p for s in spec["steps"] for a in s["actions"] for p in om.check_action_fields(a)]
        if problems:
            return _result(False, "; ".join(problems))
        return _result(True, "no vehicle at the home pad: buy a launcher", "vehicle", "", f"org-launcher-{n}", spec,
                       float(k.LAUNCHER_COST_USD))
    aid = asm["assembly_id"]
    slug = _slug(aid)
    try:
        if fuelled(asm):
            spec = om.payload_mission(assembly_id=aid, ascent_source=source(ASCENT_PAYLOAD),
                                      payload_fdir_source=source(PAYLOAD_FDIR))
            cost = round(k.POWER_KIT2_COST_USD * (1 + k.INSURANCE_PREMIUM), 2)
            return _result(True, "vehicle fuelled: payload launch", "payload", aid, f"org-payload-{slug}", spec, cost)
        if float(asm.get("fuel_t") or 0) > 0:
            return _result(False, "vehicle partly fuelled: needs a human", "", aid)
        fsrc = source(VEHICLE_FDIR)
        # ascent_starter_0t.py no longer hashes to a QUALIFIED_ASCENT entry (edited after HITL), so the
        # builder refuses it. The prep steps precede upload_ascent and do not depend on the ascent
        # program, so build from the qualified 11.6 t script and drop everything from upload_ascent on.
        full = om.first_orbit_mission(ascent_source=source(ASCENT_PAYLOAD), payload_t=11.6, fdir_source=fsrc,
                                      fdir_sha12=sha12(fsrc), assembly_id=aid)
        steps: list[dict] = []
        for s in full["steps"]:
            if s["name"] == "upload_ascent":
                break
            if s["name"] == "upload_fdir":
                continue   # uploaded once already (receipt seq 2841) and bound by name on later vehicles (seq 5100): bind only
            steps.append(s)
        spec = {"name": "orbit-prep", "assembly_id": aid, "steps": steps}
        problems = validate_spec(spec)
        if problems:
            return _result(False, "; ".join(problems), "", aid)
        return _result(True, "vehicle empty: fuel and bind the survival program", "prep", aid, f"org-prep-{slug}", spec,
                       float(k.FUEL_LOAD_USD))
    except (MissionRefused, ValueError) as exc:
        return _result(False, str(exc), "", aid)
