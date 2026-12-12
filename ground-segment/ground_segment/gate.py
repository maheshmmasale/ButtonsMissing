"""The one seam through which actions reach the simulator.

The control loop is the only code that POSTs /v1/company/actions, and it does
so exclusively through an ActionGate. The single-writer gate (#6) can wrap or
replace the default DirectGate (budget checks, human approval, kill switch)
without touching missions or the loop.
"""

from __future__ import annotations

from typing import Any, Protocol

from .client import SpaceRaceClient


class ActionGate(Protocol):
    async def submit(
        self, idempotency_key: str, actions: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """Send one keyed batch. Returns {queued, deduplicated, ...}; raises on rejection."""
        ...


class DirectGate:
    """Pass-through gate: validated, keyed, retried POST via SpaceRaceClient."""

    def __init__(self, client: SpaceRaceClient) -> None:
        self.client = client

    async def submit(
        self, idempotency_key: str, actions: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return await self.client.submit_actions(
            idempotency_key=idempotency_key, actions=actions
        )


def stopped(store):
    """Shared across restarts. Set via python -m ground_segment.gate stop|resume."""
    entry = store.get_cache("dispatch_stopped")
    return bool(entry and entry["data"])


def fresh_pulse(store, epoch, max_age_seconds=10):
    import json
    from datetime import datetime, timezone

    row = store._fetchone(
        "SELECT tick, received_at, payload_json FROM stream_packets "
        "WHERE stream_epoch=? AND kind='telemetry_pulse' ORDER BY seq DESC LIMIT 1",
        (epoch,),
    )
    if not row:
        return None
    age = (
        datetime.now(timezone.utc) - datetime.fromisoformat(row["received_at"])
    ).total_seconds()
    if (
        not 0 <= age <= max_age_seconds
        or store.get_cursor()["last_tick"] - row["tick"] > max_age_seconds
    ):
        return None
    data = json.loads(row["payload_json"])
    return dict(data, tick=row["tick"])


def check_funds(pulse, maximum):
    from decimal import Decimal

    cash = Decimal(str(pulse.get("cash", pulse.get("cash_usd", -1))))
    if not cash.is_finite() or not 0 <= maximum <= cash:
        raise ValueError("Insufficient verified cash")


def allow_dispatch(store, directive):
    """Hold on a pause or stale data. A changed or expired approval is terminal."""
    if stopped(store):
        return False
    from .policy import allowed

    if not allowed({"steps": [directive]}):
        return False
    mid = directive["mission_id"]
    if not mid.startswith("swarm-"):
        return True
    import json

    from .missions import MissionEngine

    row = store._fetchone(
        "SELECT spec_json,step_index,phase,status,attempt FROM missions WHERE mission_id=?",
        (mid,),
    )
    spec = json.loads(row["spec_json"]) if row else {}
    approval = (store.get_cache("approval:" + mid) or {}).get("data")
    if not approval or approval["spec"] != spec:
        raise ValueError("Missing swarm approval")
    from .approvals import human_required

    if human_required(spec, approval["max_cost_usd"]) and not approval.get(
        "approved_by"
    ):
        raise ValueError("Human approval required")
    from .resources import conflicts

    if conflicts(store, spec, mid):
        return False
    index = row["step_index"]
    if (
        row["status"] != "RUNNING"
        or row["phase"] != "SENT"
        or row["attempt"] != 0
        or not 0 <= index < len(spec["steps"])
    ):
        raise ValueError("Inactive or invalid mission step")
    step = spec["steps"][index]
    if directive["actions"] != step["actions"] or directive[
        "idempotency_key"
    ] != MissionEngine.step_key(mid, index, step["name"], 0):
        raise ValueError("Unapproved batch")
    epoch = store.get_cursor()["stream_epoch"]
    if epoch != approval["epoch"]:
        raise ValueError("Match changed")
    pulse = fresh_pulse(store, epoch)
    if pulse is None:
        return False
    if pulse["tick"] > approval["expires_tick"]:
        raise ValueError("Expired proposal")
    check_funds(pulse, approval["max_cost_usd"])
    if pulse.get("command_queue_len", 0):
        return False
    # A receipt seen during a weather hold cannot certify an order we have not sent.
    baseline = "dispatch:" + directive["idempotency_key"]
    if not store.get_cache(baseline):
        store.set_cache(baseline, store.get_cursor()["last_seq"])
    return True


if __name__ == "__main__":
    import argparse

    from .config import load_settings
    from .db import GroundStore

    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("stop", "resume"))
    args = parser.parse_args()
    settings = load_settings()
    db = GroundStore(settings.database_url, settings.db_path)
    db.set_cache("dispatch_stopped", args.command == "stop")
    print("dispatch_stopped:", stopped(db))
    db.close()
