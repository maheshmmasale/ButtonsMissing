"""Accept rule for incoming licence purchases. Synthetic contracts only; nothing is sent."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ground_segment.accept import decide, normalize, price_book, process
from ground_segment.api import create_app
from ground_segment.config import Settings
from ground_segment.control_loop import ControlLoopRuntimeState
from ground_segment.db import GroundStore
from ground_segment.ingestor import IngestorRuntimeState

US = "co-36923"
SEED = json.loads((Path(__file__).resolve().parents[1] / "deploy" / "exchange_house_offers.json").read_text())


def proposal(cid="ctr-1", payment=25000, program="edge-38545", proposer="co-buyer", counterparty=US,
             status="proposed", kind="software_license", duration=50):
    return {"contract_id": cid, "proposer_id": proposer, "counterparty_id": counterparty, "status": status,
            "payment": payment, "duration_ticks": duration, "terms": {"kind": kind, "program_id": program}}


@pytest.fixture
def store(tmp_path):
    s = GroundStore(db_path=str(tmp_path / "a.db"))
    s.reset_epoch(1)
    s.set_cache("exchange_house_offers", SEED)
    yield s
    s.close()


def pending(store):
    return [d for d in store.list_directives() if d["status"] == "PENDING"]


def test_price_book_only_active_real_ids(store):
    book = price_book(store)
    assert book[("software_license", "edge-38545")] == {"price": 25000.0, "capacity": 20}
    assert book[("software_license", "gnc-38071")] == {"price": 10000.0, "capacity": 1}
    assert not any(k[0] == "blueprint_license" for k in book)  # staged, placeholder id


@pytest.mark.parametrize("over,ok,why", [
    ({}, True, "accept edge-38545"),
    ({"payment": 24999}, False, "< list"),
    ({"program": "edge-999"}, False, "not in price book"),
    ({"counterparty": "co-other"}, False, "not a proposal to us"),
    ({"proposer": US}, False, "not a proposal to us"),
    ({"status": "active"}, False, "not open"),
    ({"kind": "haulage"}, False, "not sold"),
    ({"payment": "abc"}, False, "not numeric"),
    ({"payment": float("inf")}, False, "not positive"),
    ({"duration": 5000}, False, "out of range"),
])
def test_policy_matrix(store, over, ok, why):
    got, reason = decide(normalize(proposal(**over)), US, price_book(store), {}, set())
    assert got is ok and why in reason


def test_blocklist_and_unparsed(store):
    assert decide(normalize(proposal()), US, price_book(store), {}, {"co-buyer"}) == (False, "proposer blocklisted")
    assert decide(normalize({"weird": 1}), US, price_book(store), {}, set())[0] is False


def test_shadow_by_default_logs_without_enqueuing(store):
    new = process(store, [proposal()], US, 100)
    assert new[0]["action"] == "accept_shadow" and pending(store) == []


def test_live_enqueues_once_and_counts_capacity(store):
    store.set_cache("exchange_accept_mode", "live")
    process(store, [proposal("ctr-1", program="gnc-38071", payment=10000)], US, 100)
    process(store, [proposal("ctr-1", program="gnc-38071", payment=10000)], US, 101)  # same contract again
    d = pending(store)
    assert len(d) == 1 and d[0]["idempotency_key"] == "bm-accept-ctr-1"
    assert d[0]["actions"] == [{"kind": "accept_p2p_contract", "contract_id": "ctr-1"}]
    second = process(store, [proposal("ctr-2", program="gnc-38071", payment=10000)], US, 102)
    assert second[0]["action"] == "reject" and "sold out" in second[0]["reason"]  # ascent capacity 1


def test_kill_switch_defers_live_accept(store):
    store.set_cache("exchange_accept_mode", "live")
    store.set_cache("dispatch_stopped", True)
    assert process(store, [proposal()], US, 100) == [] and pending(store) == []
    store.set_cache("dispatch_stopped", False)
    assert process(store, [proposal()], US, 101)[0]["action"] == "accept_enqueued"


def test_off_mode_ignores(store):
    store.set_cache("exchange_accept_mode", "off")
    assert process(store, [proposal()], US, 100) == []


def test_operator_routes(store):
    settings = Settings(spacerace_api_url="https://sim.example.com", spacerace_api_token="", spacerace_site_gate="",
                        database_url="", db_path="", host="127.0.0.1", port=8080, control_tick_seconds=0.1,
                        internal_api_key="k", anthropic_api_key="", durable_api_key="")
    client = TestClient(create_app(settings, store, IngestorRuntimeState(), ControlLoopRuntimeState()))
    h = {"X-Internal-Key": "k"}
    assert client.get("/exchange/accepts").status_code == 401
    assert client.get("/exchange/accepts", headers=h).json()["mode"] == "shadow"
    assert client.post("/exchange/accept-mode", params={"mode": "bogus"}, headers=h).status_code == 400
    assert client.post("/exchange/accept-mode", params={"mode": "live"}, headers=h).json()["mode"] == "live"
    assert client.get("/exchange/accepts", headers=h).json()["price_book"]["software_license:edge-38545"]["price"] == 25000.0
