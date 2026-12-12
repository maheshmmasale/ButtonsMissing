import asyncio

import httpx
from fastapi.testclient import TestClient
from test_ground_segment import _make_settings

from ground_segment.api import create_app
from ground_segment.client import SpaceRaceClient
from ground_segment.control_loop import ControlLoopRuntimeState
from ground_segment.db import GroundStore
from ground_segment.ingestor import IngestorRuntimeState
from ground_segment.market import SOURCES, poll_market, sample


def test_history(tmp_path, monkeypatch):
    store = GroundStore(db_path=str(tmp_path / "data"))
    settings = _make_settings(internal_key="testing")
    paths = []

    def respond(req):
        paths.append(req.url.path)
        key = next(k for p, k in SOURCES.values() if req.url.path == "/v1/" + p)
        body = {"tick": store.get_cursor()["last_tick"]}
        if key is not None:
            body[key] = {} if key == "macro_economy" else []
        return httpx.Response(200, json=body)

    async def run(patch):
        async with httpx.AsyncClient(
            base_url="https://sim.example.com", transport=httpx.MockTransport(respond)
        ) as http:
            client = SpaceRaceClient(settings, http)
            ticks = iter(range(10, 10 + 2 * 2 * len(SOURCES)))

            async def advance(delay):
                tick = next(ticks, None)
                if tick is None:
                    raise asyncio.CancelledError
                store._execute("UPDATE stream_cursor SET last_tick=?", (tick,))

            patch.setattr(asyncio, "sleep", advance)
            try:
                await poll_market(store, client)
            except asyncio.CancelledError:
                pass
            await sample(store, client, 1, "macro")

    with monkeypatch.context() as patch:
        asyncio.run(run(patch))
    order = ["/v1/" + p for p, k in SOURCES.values()]
    first = 5 % len(order)  # tick 10 -> slot 5
    assert paths == (order[first:] + order[:first]) * 2 + ["/v1/market/macro"]
    for source in SOURCES:
        rows = store.market_history(source, limit=10)
        assert len(rows) == 2
        store.record_market(0, source, rows[0]["payload"])
        assert len(store.market_history(source, limit=10)) == 2
    with TestClient(
        create_app(settings, store, IngestorRuntimeState(), ControlLoopRuntimeState())
    ) as api:
        url = "/query/market?source=macro"
        assert api.get(url).status_code == 401
        assert (
            api.get(url, headers={"X-Internal-Key": "testing"}).json()["snapshots"][0][
                "tick"
            ]
            == 28  # macro hits slot 14 (ticks 28-29) of its 7-slot cycle
        )
    store.close()


def test_throttle_stops_all_sources(tmp_path, monkeypatch):
    store = GroundStore(db_path=str(tmp_path / "test.db"))
    store._execute("UPDATE stream_cursor SET last_tick=10")
    delays = []

    async def clock(delay):
        delays.append(delay)
        if len(delays) > 1:
            raise asyncio.CancelledError

    async def run():
        async with httpx.AsyncClient(
            base_url="https://sim.example.com",
            transport=httpx.MockTransport(
                lambda req: httpx.Response(429, headers={"Retry-After": "17"})
            ),
        ) as http:
            try:
                await poll_market(store, SpaceRaceClient(_make_settings(), http))
            except asyncio.CancelledError:
                pass

    monkeypatch.setattr(asyncio, "sleep", clock)
    asyncio.run(run())
    assert delays == [1, 17]
    assert not store.market_history("macro")
    store.close()


def test_new_opportunity_triggers_once_and_never_authorizes_dispatch(tmp_path):
    from test_orchestrator import packet

    from ground_segment.market import market_brief
    from ground_segment.missions import MissionEngine
    from ground_segment.orchestrator import Orchestrator

    store = GroundStore(db_path=str(tmp_path / "shadow.db"))
    store.reset_epoch(1)
    packet(store, 1, cash=100000)
    worker = Orchestrator(MissionEngine(store), None, [])
    asyncio.run(worker.step(None, now=1))
    rfp = {
        "id": "a",
        "release_tick": 1,
        "bid_deadline_tick": 9,
        "auction_mode": "reverse_auction",
        "payout": 1000,
        "bid_count": 0,
        "title": "untrusted",
    }
    store.record_market(
        1, "rfps", {"tick": 1, "rfps": [rfp, dict(rfp, id="b", my_bid={})]}
    )
    result = asyncio.run(worker.step(None, now=2))
    assert result["summary"]["events"] == ["market", "rfp"]
    assert result["summary"]["market"]["rfps"]["facts"] == [
        {"id": "a", "closes": 9, "ceiling": 1000, "bids": 0, "bond_reserve": 100}
    ]
    assert result["result"] == "wait" and not store.list_directives()
    assert asyncio.run(worker.step(None, now=3)) is None
    assert market_brief(store, 9)["rfps"]["facts"] == []
    # freshness window is one full cycle: SLOT_TICKS * len(SOURCES) = 14 ticks
    assert market_brief(store, 16) == {}
    store.close()
