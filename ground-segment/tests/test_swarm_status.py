from fastapi.testclient import TestClient
from test_status_page import HTML, _client

from ground_segment.audit import AuditLog
from ground_segment.swarm_status import observer_app


def test_redacted_decision(tmp_path):
    client, db = _client(tmp_path)
    try:
        db.set_cache("swarm_runtime", {"mode": "shadow", "cap": 5})
        db.set_cache("swarm_spend", 50000)
        db.set_cache("dispatch_stopped", True)
        AuditLog(db).append(
            "swarm",
            "decision",
            {
                "decision": {"choice": "WAIT", "reason": "risk"},
                "result": "wait",
                "summary": {
                    "tick": 230,
                    "cash": 999999,
                    "proposals": [{"id": "fuel-1"}],
                    "events": ["heartbeat"],
                },
                "specialists": {
                    "grounded": {"diagnostic": "private-text"},
                    "vetoed": [{"id": "launch-1"}],
                    "generated": {"trader": []},
                },
                "model_call": {
                    "text": "private-output",
                    "usage": {
                        "cache_read_input_tokens": 1363,
                        "cache_creation_input_tokens": 0,
                    },
                },
            },
        )
        with TestClient(observer_app(db, "internal-secret")) as obs:
            assert obs.post("/directives").status_code == 404
            for app in (obs, client):
                assert app.get("/swarm").status_code == 401
                api = app.get(
                    "/swarm?limit=1", headers={"X-Internal-Key": "internal-secret"}
                )
                assert api.status_code == 200
                assert api.json()["decisions"][0]["cache_read"] == 1363
                html = app.get("/status", headers=HTML).text
                for part in (
                    "SHADOW",
                    "WAIT",
                    "fuel-1",
                    "launch-1",
                    "1363",
                    "Flight hold on",
                    "pause on",
                    "0.0500",
                ):
                    assert part in html
                for secret in (
                    "private-text",
                    "private-output",
                    "internal-secret",
                    "999999",
                ):
                    assert secret not in api.text
                    assert secret not in html
    finally:
        db.close()
