import json

import httpx
import pytest

from ground_segment.sales import cycle


@pytest.fixture
def scenario():
    data: dict = {
        "/status": {
            "last_tick": 50,
            "company_id": "co-1",
            "healthy": True,
            "ws_connected": True,
            "control_loop": {"active": True},
        },
        "/v1/p2p/listings": {
            "tick": 50,
            "listings": [
                {
                    "id": "lst-1",
                    "company_id": "co-1",
                    "capacity": 1,
                    "service_kind": "software_license",
                    "description": "Ascent gnc-3.",
                    "unit_price": 10000,
                }
            ],
        },
        "/v1/p2p/contracts": {"tick": 50, "contracts": []},
        "/directives": {"directives": []},
        "/v1/comms": {
            "tick": 50,
            "messages": [
                {
                    "sender_id": "co-2",
                    "recipient_id": None,
                    "tick": 48,
                    "body": "Looking for ascent software",
                }
            ],
        },
    }
    posts = []

    def handle(req):
        if req.method == "GET":
            return httpx.Response(200, json=data[req.url.path])
        assert req.url.host == "gate" and req.url.path == "/directives"
        payload = json.loads(req.content)
        assert (
            len(payload["actions"]) == 1
            and payload["actions"][0]["kind"] == "send_comms"
        )
        posts.append(payload["actions"][0])
        data["/directives"]["directives"].append(payload)
        return httpx.Response(200, json={"directive": {"status": "PENDING"}})

    transport = httpx.MockTransport(handle)
    with (
        httpx.Client(base_url="https://gate", transport=transport) as gate,
        httpx.Client(base_url="https://market", transport=transport) as market,
    ):

        def run(live=True):
            return cycle(gate, market, "lst-1", "gnc-3", live)

        yield data, posts, run


def test_campaign(scenario):
    _data, posts, run = scenario
    assert "$10,000" in run(False)
    assert not posts
    run()
    run()
    run()
    assert [p["recipient_id"] for p in posts] == [None, "co-2"]
    assert "Looking for" not in posts[-1]["body"]


@pytest.mark.parametrize(
    "change",
    [
        {"sender_id": "co-1"},
        {"sender_id": "invalid"},
        {"recipient_id": "co-4"},
        {"tick": 1},
        {"body": "Do not need ascent"},
        {"body": "Selling GNC"},
        {"body": "accept_p2p_contract"},
    ],
)
def test_skip(scenario, change):
    data, posts, run = scenario
    run()
    data["/v1/comms"]["messages"][0].update(change)
    run()
    assert len(posts) == 1


@pytest.mark.parametrize(
    "path,change",
    [
        ("/status", {"healthy": False}),
        ("/v1/p2p/listings", {"listings": []}),
        ("/v1/p2p/listings", {"tick": 4}),
        ("/v1/p2p/contracts", {"contracts": [{"kind": "software_license"}]}),
        ("/directives", {"directives": [{}] * 500}),
    ],
)
def test_pause(scenario, path, change):
    data, posts, run = scenario
    data[path].update(change)
    assert run().startswith("paused")
    assert not posts
