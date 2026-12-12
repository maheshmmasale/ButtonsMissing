"""Export committed mission logs to a configured CloudEvents receiver.

No simulator calls. Acknowledgements track transport only, never mission success.
"""

from __future__ import annotations

import hashlib
import json

import httpx

from .log import log_event


def events(store, mission_id: str):
    """Return redacted transition evidence, never action bodies or arbitrary log text."""
    rows = store._fetchall(
        """SELECT mission_id, step_index, attempt, phase, tick, created_at
           FROM mission_log WHERE mission_id=?
           ORDER BY created_at, step_index, attempt, phase""",
        (mission_id,),
    )
    for row in rows:
        evidence = store._fetchall(
            """SELECT stream_epoch, seq, tick, kind, role FROM mission_verifications
               WHERE mission_id=? AND step_index=? AND attempt=? AND created_at<=?
               ORDER BY stream_epoch, seq""",
            (mission_id, row["step_index"], row["attempt"], row["created_at"]),
        )
        if row["phase"] in ("STEP_VERIFIED", "DONE") and not evidence:
            raise ValueError("Completion has no recorded packet")
        identity = [
            mission_id,
            row["step_index"],
            row["attempt"],
            row["phase"],
            row["created_at"],
        ]
        yield {
            "specversion": "1.0",
            "id": hashlib.sha256(json.dumps(identity).encode()).hexdigest(),
            "source": "urn:buttonsmissing:ground-segment",
            "type": "com.buttonsmissing.mission.transition",
            "time": row.pop("created_at"),
            "data": {**row, "evidence": evidence},
        }


def export(store, mission_id: str, url: str, key: str, client: httpx.Client) -> int:
    endpoint = httpx.URL(url)
    if (
        endpoint.scheme != "https"
        or not endpoint.host.endswith(".durableintel.com")
        or endpoint.userinfo
        or endpoint.query
        or endpoint.fragment
        or not key.strip()
        or key.strip().lower() == "placeholder"
    ):
        raise ValueError("Missing Durable credential or invalid receiver URL")
    receiver = hashlib.sha256(str(endpoint).encode()).hexdigest()
    count = 0
    for event in events(store, mission_id):
        event_id = event["id"]
        ack = f"trace:{receiver}:{event_id}"
        if store.get_cache(ack):
            continue
        response = client.post(
            endpoint,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/cloudevents+json",
                "Idempotency-Key": event_id,
            },
            json=event,
            follow_redirects=False,
        )
        if not response.is_success:
            raise ValueError(f"Trace receiver returned HTTP {response.status_code}")
        store.set_cache(ack, {"status": response.status_code})
        log_event(
            "durable_trace", "accepted", event_id=event_id, status=response.status_code
        )
        count += 1
    return count
