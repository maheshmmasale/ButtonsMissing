import json

import httpx
import pytest

from ground_segment.sales import cycle


@pytest.fixture
def scenario():
    data: dict = {
        "/v1/leaderboard": {
            "tick": 50,
            "leaderboard": [
                {
                    "rank": 44,
                    "score": {
                        "company_id": "co-1",
                        "net_economic_value": 100,
                        "contracts_completed": 0,
                    },
                },
                {
                    "rank": 40,
                    "score": {"company_id": "co-4", "net_economic_value": 140},
                },
            ],
        },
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
        "/v1/company/events": {
            "tick": 50,
            "comms": [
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

        def run(live=True, **kwargs):
            return cycle(gate, market, "lst-1", "gnc-3", live, **kwargs)

        yield data, posts, run


def test_campaign(scenario):
    _data, posts, run = scenario
    assert "$10,000" in run(False)
    assert not posts
    run()
    run()
    run()
    assert [p["recipient_id"] for p in posts] == ["co-2", None]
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
    data["/v1/company/events"]["comms"][0].update(change)
    run()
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


@pytest.fixture
def products(scenario):
    data, posts, run = scenario
    data["/directives"]["directives"].append({"idempotency_key": "sales-lst-1-public"})
    data["/v1/p2p/listings"]["listings"].append(
        {
            "id": "lst-2",
            "company_id": "co-1",
            "unit_price": 25000,
            "capacity": 20,
            "service_kind": "software_license",
            "description": "Base survival (step_site edge-38545):",
        }
    )
    data["/v1/company/events"]["comms"][0].update(
        body="Need debris protection", recipient_id="co-1"
    )
    return data, posts, run


def test_survival(products):
    data, posts, run = products
    opts = {"survival": ("lst-2", "edge-38545")}
    preview = run(False, **opts)
    assert "gap40=40" in preview and "$25,000" in preview and not posts
    run(**opts)
    data["/v1/company/events"]["comms"][0]["body"] = "Need ascent"
    run(**opts)
    run(**opts)
    assert [p["recipient_id"] for p in posts] == ["co-2", None]
    assert all("edge-38545" in p["body"] and "4/4" in p["body"] for p in posts)


@pytest.mark.parametrize(
    "change",
    [
        {"capacity": 0},
        {"company_id": "co-2"},
        {"description": "edge-385450"},
        {"unit_price": 0},
    ],
)
def test_invalid_offer(products, change):
    data, posts, run = products
    data["/v1/p2p/listings"]["listings"][1].update(change)
    run(survival=("lst-2", "edge-38545"))
    assert not posts


def test_no_claim_for_other_program(products):
    data, posts, run = products
    data["/v1/p2p/listings"]["listings"][1]["description"] = "edge-4"
    run(survival=("lst-2", "edge-4"))
    assert not posts


@pytest.mark.parametrize(
    "orbit,topic", [(True, "survival_license"), (False, "ascent_license")]
)
def test_reviewed_lead(products, orbit, topic):
    data, posts, run = products
    data["/v1/leaderboard"]["leaderboard"][1]["score"].update(
        earth_orbit_achieved=orbit, physical_off_earth_assets_value=50000
    )
    opts = {"prospect": "co-4", "survival": ("lst-2", "edge-38545")}
    run(False, **opts)
    assert not posts
    run(**opts)
    run(**opts)
    assert (
        len(posts) == 1
        and posts[0]["recipient_id"] == "co-4"
        and posts[0]["topic"] == topic
    )


@pytest.mark.parametrize(
    "reason",
    ["self", "unknown", "stale", "no product", "opt out", "previous", "contract"],
)
def test_direct_never_defaults_to_public(products, reason):
    data, posts, run = products
    board = data["/v1/leaderboard"]
    board["leaderboard"][1]["score"].update(
        earth_orbit_achieved=True, physical_off_earth_assets_value=40000
    )
    if reason == "stale":
        board["tick"] = 0
    if reason == "opt out":
        data["/v1/company/events"]["comms"][0].update(
            sender_id="co-4", body="no messages"
        )
    if reason == "previous":
        data["/directives"]["directives"].append(
            {
                "idempotency_key": "team",
                "actions": [{"kind": "send_comms", "recipient_id": "co-4"}],
            }
        )
    if reason == "contract":
        data["/v1/p2p/contracts"]["contracts"] = [{}]
    run(
        prospect={"self": "co-1", "unknown": "co-999"}.get(reason, "co-4"),
        survival=None if reason == "no product" else ("lst-2", "edge-38545"),
    )
    assert not posts


def test_intel_interest(scenario):
    data, posts, run = scenario
    url = "https://example.org"
    data["/directives"]["directives"].append({"idempotency_key": "sales-lst-1-public"})
    data["/v1/p2p/listings"]["listings"].append(
        {
            "id": "lst-9",
            "company_id": "co-1",
            "unit_price": 25,
            "capacity": 1,
            "service_kind": "survey_intel",
            "description": url,
        }
    )
    msg = data["/v1/company/events"]["comms"][0]
    msg.update(topic="market_intel", body="company history")
    run(intel_url=url)
    assert not posts
    msg.update(recipient_id="co-1")
    run(intel_url=url)
    run(intel_url=url)
    assert len(posts) == 1 and posts[0]["recipient_id"] == "co-2"
    assert "human approval" in posts[0]["body"]
