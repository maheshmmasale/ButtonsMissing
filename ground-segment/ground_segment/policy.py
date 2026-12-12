"""Operational limits shared by the chooser, approvals and action gate."""

import os
from datetime import datetime, timezone

from .resources import actions


def unattended():
    value = os.getenv("SWARM_UNATTENDED_AT")
    if not value:
        return False
    start = datetime.fromisoformat(value)
    if start.utcoffset() is None:
        raise ValueError("SWARM_UNATTENDED_AT requires a timezone")
    return datetime.now(timezone.utc) >= start


def allowed(spec):
    return not unattended() or all(
        a.get("kind") in {"repay_credit", "repair_assembly"} for a in actions(spec)
    )


def pause(db, reason):
    db.set_cache("dispatch_stopped", True)
    db.set_cache("swarm_stop_reason", reason)


def errors(db, failed):
    n = (db.get_cache("swarm_errors") or {}).get("data", 0)
    if failed or n:
        db.set_cache("swarm_errors", n + 1 if failed else 0)
    if failed and n >= 2:
        pause(db, "provider_errors")
