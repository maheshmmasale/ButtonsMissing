"""ButtonsMissing Exchange: catalog, base rentals, trust, 5% fee, dealer drafts. Synthetic snapshots only."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ground_segment.api import create_app
from ground_segment.config import Settings
from ground_segment.control_loop import ControlLoopRuntimeState
from ground_segment.db import GroundStore
from ground_segment.exchange import (
    FEE_BPS, HOUSE_ID, build_exchange, clean, dealer_quote, render_exchange_html, trust_score,
)
from ground_segment.ingestor import IngestorRuntimeState

LEADERBOARD = {"tick": 2100, "leaderboard": [
    {"rank": 1, "score": {"company_id": "co-good", "name": "GoodCo", "earth_orbit_achieved": True,
                          "reliability_score": 0.9, "rud_count": 0, "contracts_defaulted": 0, "penalties": 0}},
    {"rank": 9, "score": {"company_id": "co-risky", "name": "RiskyCo", "earth_orbit_achieved": False,
                          "reliability_score": 0.5, "rud_count": 2, "contracts_defaulted": 1, "penalties": 10}},
]}
LISTINGS = {"tick": 2100, "listings": [  # shapes as served by GET /v1/p2p/listings
    {"id": "lst-1", "company_id": "co-good", "service_kind": "software_license", "node_id": "earth",
     "unit_price": 50000.0, "capacity": 5, "description": "Ascent GNC <script>alert(1)</script>", "updated_tick": 2000},
    {"id": "lst-2", "company_id": "co-risky", "service_kind": "commodity_supply", "node_id": "leo_return",
     "unit_price": 1200.0, "capacity": 40, "description": "LOX at leo_return", "updated_tick": 2050},
]}
RFPS = {"tick": 2100, "rfps": [], "public_utilities": [  # shape as served in GET /v1/rfps
    {"assembly_id": "asm-37117", "company_id": "co-good", "company_name": "GoodCo", "label": "leo_shipyard_1",
     "node_id": "leo_return", "reliability_score": 0.85,
     "tariff": {"depot_price_per_t": {"lox": 1400.0}, "pad_fee_per_landing": None, "power_price_per_kwh": 0.35,
                "public_access": True, "relay_price_per_cmd": 40.0, "shipyard_fee_per_t": 5500.0}},
    {"assembly_id": "asm-private", "company_id": "co-good", "company_name": "GoodCo", "label": "private",
     "node_id": "geo_ring", "tariff": {"public_access": False, "power_price_per_kwh": 0.1}},
]}


@pytest.fixture
def store(tmp_path):
    s = GroundStore(db_path=str(tmp_path / "x.db"))
    s.reset_epoch(1)
    for source, payload in (("leaderboard", LEADERBOARD), ("listings", LISTINGS), ("rfps", RFPS)):
        s.record_market(1, source, payload)
    yield s
    s.close()


def offers(x, **kw):
    return [o for o in x["offers"] if all(o.get(k) == v for k, v in kw.items())]


def test_trust_score_rewards_track_record():
    good, risky = (trust_score(r["score"]) for r in LEADERBOARD["leaderboard"])
    assert good == 30 + 36 + 15 + 15 and 0 <= risky < 40


def test_catalog_modes_fees_and_trust(store):
    x = build_exchange(store, 2100)
    lic = offers(x, offer_id="lst:lst-1")[0]
    assert lic["mode"] == "intro" and lic["buyer_price"] == 50000.0 and lic["house_fee"] == 2500.0
    assert lic["fee_paid_by"] == "seller" and lic["trust"] == trust_score(LEADERBOARD["leaderboard"][0]["score"])
    lox = offers(x, offer_id="lst:lst-2")[0]
    assert lox["mode"] == "dealer" and lox["buyer_price"] == 1260.0 and lox["house_fee"] == 60.0
    assert x["fee_bps"] == FEE_BPS == 500


def test_all_public_bases_are_rentable_rows_private_excluded(store):
    x = build_exchange(store, 2100)
    bases = offers(x, source="base")
    kinds = sorted(o["kind"] for o in bases)
    assert kinds == ["comms relay", "fuel depot (lox)", "power grid", "shipyard berth"]
    assert not any(o["assembly_id"] == "asm-private" for o in bases)
    depot = offers(x, kind="fuel depot (lox)")[0]
    assert depot["how_to_rent"] == {"kind": "buy_depot_fuel", "spacecraft_id": "<your assembly at leo_return>",
                                    "depot_assembly_id": "asm-37117", "propellant": {"lox": "<tonnes>"},
                                    "max_unit_price": 1400.0}
    assert offers(x, kind="power grid")[0]["how_to_rent"]["kind"] == "subscribe_power_grid"
    assert offers(x, kind="shipyard berth")[0]["how_to_rent"]["kind"] == "commission_shipyard_build"
    assert x["counts"]["bases"] == 4


def test_house_offers_first_and_verified_badge(store):
    store.set_cache("exchange_house_offers", [{"kind": "equatorial launch slot", "node_id": "earth_pacific_sea_alpha",
                                                "unit_price": 20000, "description": "lat 0.05 deg, 0-180 corridor"}])
    store.set_cache("exchange_verified_sellers", ["co-good"])
    x = build_exchange(store, 2100)
    assert x["offers"][0]["seller_id"] == HOUSE_ID and x["offers"][0]["mode"] == "house"
    assert x["offers"][0]["how_to_buy"]["counterparty_id"] == HOUSE_ID
    assert offers(x, offer_id="lst:lst-1")[0]["verified"] is True
    assert offers(x, offer_id="lst:lst-2")[0]["verified"] is False


def test_dealer_quote_two_escrowed_legs_and_custody_rule():
    q = dealer_quote("co-risky", "leo_return", "lox", 10, 1200.0, buyer_id="co-buyer")
    assert q["seller_cost"] == 12000.0 and q["buyer_price"] == 12600.0 and q["house_margin"] == 600.0
    leg1 = q["leg1_source_from_seller"]["actions"][0]
    leg2 = q["leg2_buyer_proposes_to_us"]["actions"][0]
    assert leg1["counterparty_id"] == "co-risky" and leg1["payment"] == 12000.0
    assert leg2["counterparty_id"] == HOUSE_ID and leg2["payment"] == 12600.0
    assert leg1["terms"] == leg2["terms"] == {"kind": "commodity_delivery", "node_id": "leo_return",
                                              "commodity": "lox", "quantity": 10}
    assert "leg 1 settled" in q["leg3_we_accept_after_custody"]["precondition"]
    with pytest.raises(ValueError):
        dealer_quote("co-x", "earth", "lox", 0, 10)
    with pytest.raises(ValueError):
        dealer_quote(HOUSE_ID, "earth", "lox", 1, 10)


def test_untrusted_text_is_capped_and_escaped(store):
    assert len(clean("x" * 1000)) <= 241 and "\x07" not in clean("a\x07b")
    page = render_exchange_html(build_exchange(store, 2100))
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page


def test_routes_public_read_and_internal_writes(store, tmp_path: Path):
    settings = Settings(spacerace_api_url="https://sim.example.com", spacerace_api_token="", spacerace_site_gate="",
                        database_url="", db_path="", host="127.0.0.1", port=8080, control_tick_seconds=0.1,
                        internal_api_key="k", anthropic_api_key="", durable_api_key="")
    client = TestClient(create_app(settings, store, IngestorRuntimeState(), ControlLoopRuntimeState()))
    page = client.get("/exchange")
    assert page.status_code == 200 and "ButtonsMissing Exchange" in page.text
    data = client.get("/exchange.json").json()
    assert data["counts"]["offers"] == 6 and data["fee_bps"] == 500
    q = client.get("/exchange/quote", params={"seller_id": "co-risky", "node_id": "leo_return", "commodity": "lox",
                                              "quantity": 2, "seller_unit_price": 100}).json()
    assert q["buyer_price"] == 210.0
    assert client.get("/exchange/quote", params={"seller_id": "co-x", "node_id": "n", "commodity": "lox",
                                                 "quantity": 0, "seller_unit_price": 1}).status_code == 400
    assert client.post("/exchange/house", json=[]).status_code == 401  # internal key required
    assert client.post("/exchange/verify", json=["co-good"], headers={"X-Internal-Key": "k"}).json()["verified"] == 1


def test_seed_house_offers_file_active_flag_and_evidence(store):
    import json as _json
    seed = _json.loads((Path(__file__).resolve().parents[1] / "deploy" / "exchange_house_offers.json").read_text())
    store.set_cache("exchange_house_offers", seed)
    house = [o for o in build_exchange(store, 2100)["offers"] if o["mode"] == "house"]
    assert len(house) == 2  # autopilot + ascent; base-in-a-box is staged (active: false) until its blueprint exists
    lic = [o for o in house if o["how_to_buy"]["terms"].get("program_id") == "edge-38545"][0]
    assert lic["how_to_buy"]["terms"] == {"kind": "software_license", "program_id": "edge-38545"}
    assert lic["how_to_buy"]["payment"] == 25000.0 and "4/4 survived" in lic["evidence"]
