import pytest
from pydantic import ValidationError

from ground_segment.services import Offer, drafts, review_terms


def example(**overrides):
    flight = {
        "id": "f1",
        "phase": "ascent",
        "outcome": "success",
        "program_id": "gnc-test",
        "achieved_periapsis_m": 160000,
    }
    ride = {
        "origin": "port",
        "destination": "orbit",
        "commodity": "metals",
        "qualified_t": 10,
        "committed_t": 8,
        "cost_per_t": 10000,
    }
    return Offer(
        flight=flight | overrides, program_id="gnc-test", license_cost=100, ride=ride
    )


@pytest.mark.parametrize(
    "change",
    [
        {"outcome": "crash"},
        {"program_id": "gnc-other"},
        {"achieved_periapsis_m": 144999},
        {"phase": "landing"},
        {"id": ""},
        {"id": True},
    ],
)
def test_proof(change):
    assert not drafts(example(**change))


def test_license():
    offer = example()
    offer.ride.committed_t = 10
    assert len(drafts(offer)) == 1
    listing = drafts(offer)[0]
    assert listing["unit_price"] == 10000
    assert "gnc-test" in listing["description"]
    assert "f1 (160 km periapsis)" in listing["description"]
    assert len(listing["description"]) <= 150
    terms = {"kind": "software_license", "program_id": "gnc-test"}
    assert review_terms(offer, terms, 10000)
    assert not review_terms(offer, terms, 9999)
    assert not review_terms(offer, terms | {"unexpected": True}, 10000)
    assert not review_terms(offer, terms, float("nan"))


def test_haulage():
    offer = example()
    ride = drafts(offer)[1]
    assert ride["capacity"] == 2
    assert ride["unit_price"] == 12061
    terms = {
        "kind": "haulage",
        "from_node": "port",
        "to_node": "orbit",
        "commodity": "metals",
        "quantity": 2,
    }
    assert review_terms(offer, terms, 24122)
    for diff in [
        {"quantity": 3},
        {"quantity": True},
        {"commodity": "other"},
        {"to_node": "other"},
        {"kind": "launch_rideshare"},
    ]:
        assert not review_terms(offer, terms | diff, 50000)
    assert not review_terms(offer, terms, 24121)
    with pytest.raises(ValidationError):
        Offer.model_validate(offer.model_dump() | {"license_cost": -1})
