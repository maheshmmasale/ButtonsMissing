import time

import httpx
import pytest
from fastapi.testclient import TestClient

from ground_segment import intel, issue_report


@pytest.fixture
def example(monkeypatch, tmp_path):
    store = {}

    def blob(scope, name, value=None):
        key = (scope, name)
        if value is None:
            return (
                httpx.Response(200, json=store[key])
                if key in store
                else httpx.Response(404)
            )
        if key in store:
            return httpx.Response(412)
        store[key] = value
        return httpx.Response(201)

    monkeypatch.setattr(intel, "blob", blob)
    monkeypatch.setattr(issue_report, "blob", blob)
    monkeypatch.setenv("SELLER", "co-1")
    store["market", "latest.json"] = {
        "epoch": 2,
        "generated": int(time.time()),
        "history": {
            k: [{"tick": 100, "values": {"co-1": {"rank": 3}}}] for k in intel.TOPICS
        },
    }
    path = tmp_path / "key"
    issue_report.issue("test", path)
    assert path.stat().st_mode & 0o777 == 0o600
    with TestClient(intel.app) as c:
        yield store, c, {"Authorization": "Bearer " + path.read_text()}


def test_ticket(example, tmp_path):
    store, c, h = example
    assert c.get("/").json()["price_usd_per_query"] == 25
    req = {"topic": "company", "key": "co-1"}
    assert c.post("/query", json=req).status_code == 401
    assert (
        c.post(
            "/query",
            headers={
                "Authorization": h["Authorization"][:-6] + "abcdef"
                if not h["Authorization"].endswith("abcdef")
                else h["Authorization"][:-6] + "000000"
            },
            json=req,
        ).status_code
        == 403
    )
    assert (
        c.post(
            "/query", headers=h, json={"topic": "company", "key": "co-2"}
        ).status_code
        == 404
    )
    assert c.post("/query", headers=h, json={"topic": "sql"}).status_code == 422
    first = c.post("/query", headers=h, json=req)
    assert first.status_code == 200 and first.json()["observations"] == [
        {"tick": 100, "rank": 3}
    ]
    del store["market", "latest.json"]
    assert first.json() == c.post("/query", headers=h, json=req).json()
    assert c.post("/query", headers=h, json={"topic": "sectors"}).status_code == 409
    with pytest.raises(RuntimeError):
        issue_report.issue("test", tmp_path / "again")


def test_stale(example):
    store, c, h = example
    store["market", "latest.json"]["generated"] = 0
    assert c.post("/query", headers=h, json={"topic": "sectors"}).status_code == 503
    assert not any(k == "reports" for k, _ in store)


def test_competing_queries(example, monkeypatch):
    store, c, h = example
    original = intel.blob

    def race(scope, name, value=None):
        if scope == "reports" and value is not None:
            store[scope, name] = {"request": {"topic": "company", "key": "co-1"}}
        return original(scope, name, value)

    monkeypatch.setattr(intel, "blob", race)
    assert c.post("/query", headers=h, json={"topic": "sectors"}).status_code == 409


def test_public_fields():
    score = {
        "company_id": "co-1",
        "cash": 300,
        "net_economic_value": 400,
        "contracts_completed": 3,
        "earth_orbit_achieved": True,
    }
    data = intel.project(
        "leaderboard",
        {"payload": {"tick": 10, "leaderboard": [{"rank": 4, "score": score}]}},
    )
    assert "cash" not in data["values"]["co-1"]
    offers = [
        {
            "description": "secret",
            "company_id": "co-1",
            "capacity": cap,
            "unit_price": price,
            "service_kind": "survey_intel",
        }
        for cap, price in [(1, 40), (2, 25), (0, 1)]
    ]
    assert intel.project("listings", {"payload": {"tick": 10, "listings": offers}})[
        "values"
    ]["survey_intel"] == {"count": 2, "lowest_ask": 25, "seller": "co-1"}


def test_epoch():
    def mock(request):
        src = request.url.params["source"]
        return httpx.Response(
            200,
            json={
                "stream_tick": 10,
                "snapshots": [
                    {
                        "epoch": 1 if src == "macro" else 2,
                        "payload": {
                            "tick": 9,
                            "sectors": {},
                            "listings": [],
                            "leaderboard": [],
                        },
                    }
                ],
            },
        )

    with (
        httpx.Client(base_url="https://gate", transport=httpx.MockTransport(mock)) as c,
        pytest.raises(ValueError, match="epoch"),
    ):
        intel.snapshot(c)


def test_promote(example):
    from ground_segment.intel_sales import promote

    _, c, _ = example
    catalog = c.get("/").json()
    for data in catalog["topics"].values():
        data["samples"] = 3
    url = "https://example.org"
    state: dict = {
        "/status": {
            "last_tick": 100,
            "healthy": True,
            "ws_connected": True,
            "company_id": "co-1",
            "control_loop": {"active": True},
        },
        "/v1/p2p/listings": {"tick": 100, "listings": []},
        "/v1/p2p/contracts": {"tick": 100, "contracts": []},
    }
    actions = []

    def mock(req):
        import json

        if req.method == "GET":
            return httpx.Response(200, json=state[req.url.path])
        assert req.url.path == "/directives"
        actions.extend(json.loads(req.content)["actions"])
        return httpx.Response(200, json={"directive": {"status": "PENDING"}})

    with httpx.Client(base_url=url, transport=httpx.MockTransport(mock)) as client:
        promote(client, client, catalog, url)
        assert not actions
        promote(client, client, catalog, url, True)
        assert (
            actions[0]["unit_price"] == 25
            and actions[0]["kind"] == "publish_service_listing"
        )
        state["/v1/p2p/listings"]["listings"].append(
            actions[0] | {"company_id": "co-1", "id": "lst-3"}
        )
        promote(client, client, catalog, url, True)
        assert actions[1]["kind"] == "send_comms" and "$25" in actions[1]["body"]
        state["/v1/leaderboard"] = {
            "tick": 100,
            "leaderboard": [{"score": {"company_id": "co-2"}}],
        }
        state["/v1/company/events"] = {"tick": 100, "comms": []}
        state["/directives"] = {"directives": []}

        def dm():
            return promote(
                client, client, catalog, url, True, recipient="co-2", topic="asks"
            )

        dm()
        assert (
            actions[-1]["recipient_id"] == "co-2"
            and "$25" in actions[-1]["body"]
            and actions[-1]["kind"] == "send_comms"
        )
        state["/v1/company/events"]["comms"] = [
            {"sender_id": "co-2", "recipient_id": None, "body": "no thanks"}
        ]
        assert dm().startswith("paused")
        state["/v1/company/events"]["comms"] = []
        state["/directives"]["directives"] = [
            {"idempotency_key": "bm-market-intel-dm-co-2"}
        ]
        assert dm().startswith("paused")
        state["/directives"]["directives"] = []
        state["/v1/p2p/contracts"]["contracts"] = [{}]
        assert dm().startswith("paused")
        state["/v1/p2p/listings"]["listings"] = []
        state["/v1/p2p/contracts"]["contracts"] = []
        assert dm().startswith("paused")
        state["/v1/p2p/contracts"]["contracts"] = [{}]
        assert promote(client, client, catalog, url, True).startswith("paused")
        assert len(actions) == 3
