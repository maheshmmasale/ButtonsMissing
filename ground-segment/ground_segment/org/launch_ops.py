"""Launch planning for the org loop: pick a vehicle and build the next mission spec.

Flight programs are packaged under org/flight_sw/ (astrokit/flight_sw is not in the image).
"""

from __future__ import annotations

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


def plan(assemblies: list[dict], cash: float | None = None) -> dict[str, Any]:
    bad = _check_programs()
    if bad:
        return _result(False, bad)
    asm = pick_vehicle(assemblies)
    if asm is None:
        return _result(False, "no healthy idle vehicle at the home pad")
    aid = asm["assembly_id"]
    slug = _slug(aid)
    try:
        if fuelled(asm):
            spec = om.payload_mission(assembly_id=aid, ascent_source=source(ASCENT_PAYLOAD),
                                      payload_fdir_source=source(PAYLOAD_FDIR))
            cost = round(k.POWER_KIT_COST_USD * (1 + k.INSURANCE_PREMIUM), 2)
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
            steps.append(s)
        spec = {"name": "orbit-prep", "assembly_id": aid, "steps": steps}
        problems = validate_spec(spec)
        if problems:
            return _result(False, "; ".join(problems), "", aid)
        return _result(True, "vehicle empty: fuel and bind FDIR", "prep", aid, f"org-prep-{slug}", spec,
                       float(k.FUEL_LOAD_USD))
    except (MissionRefused, ValueError) as exc:
        return _result(False, str(exc), "", aid)
