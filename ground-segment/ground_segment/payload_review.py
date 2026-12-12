"""Read-only launch review. Compare the submitted simulation mission with the reviewed template."""

from .gate import fresh_pulse, stopped
from .orbit_mission import (
    MissionRefused,
    check_payload_preconditions,
    check_payload_spec,
    payload_mission,
)


def review(store, spec):
    try:
        problems = check_payload_spec(spec)
        if problems:
            return problems
        by = {s["name"]: s for s in spec["steps"]}
        expected = payload_mission(
            assembly_id=spec["assembly_id"],
            ascent_source=by["upload_ascent"]["actions"][0]["source"],
            payload_fdir_source=by["upload_payload_fdir"]["actions"][0]["source"],
        )
        if spec != expected:
            return [
                "Mission differs from the reviewed power kit template. Check program bindings, receipts, evidence and weather."
            ]
    except (
        MissionRefused,
        ValueError,
        TypeError,
        IndexError,
        AttributeError,
        KeyError,
    ):
        return ["Invalid payload specification"]
    return check_payload_preconditions(store, spec)


def can_send(engine, directive):
    """Revalidate the exact approved batch after any queue, restart or weather delay."""
    mid = directive["mission_id"]
    if not mid:
        return True
    m = engine.get_mission(mid)
    if not m or m["spec"].get("name") != "orbit-payload":
        return True
    db = engine.store
    epoch = db.get_cursor()["stream_epoch"]
    index = m["step_index"]
    if (
        m["status"] != "RUNNING"
        or m["phase"] != "SENT"
        or m["baseline_epoch"] != epoch
        or stopped(db)
    ):
        return False
    step, missing = engine.resolve_step(mid, m["spec"]["steps"][index])
    key = engine.step_key(mid, index, step["name"], m["attempt"])
    if (
        missing
        or directive["idempotency_key"] != key
        or directive["actions"] != step["actions"]
        or not engine._approved(m, index, step)
    ):
        return False
    pulse = fresh_pulse(db, epoch)
    if not pulse or pulse.get("command_queue_len", 0):
        return False
    if step["name"] in ("kit_build", "launch") and check_payload_preconditions(
        db, m["spec"]
    ):
        return False
    if directive["require_weather"] != step.get("require_weather", ""):
        return False
    if step["name"] == "launch":
        from .control_loop import ControlLoop

        if not ControlLoop.is_directive_ready(directive, pulse)[0]:
            return False
    return True
