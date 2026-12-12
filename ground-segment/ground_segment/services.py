"""Read-only commercial review. Pass verified inputs as JSON on stdin. No simulator client."""

import json
import math
import sys

from astrokit.economy import P2P_FEE, p2p_net
from pydantic import BaseModel, ConfigDict, Field

from .status import ORBIT_SUCCESS_OUTCOMES, STABLE_EARTH_PERIAPSIS_M

# Introductory ask based on tick 2220 Mk-I listings. See docs/services.md.
LICENSE_ASK = 10_000
MARKUP = 0.20


class Ride(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    origin: str = Field(min_length=1)
    destination: str = Field(min_length=1)
    commodity: str = Field(min_length=1)
    qualified_t: float = Field(gt=0)
    committed_t: float = Field(ge=0)
    cost_per_t: float = Field(gt=0)


class Offer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    flight: dict
    program_id: str = Field(pattern=r"^gnc-[a-zA-Z0-9_-]+$")
    license_cost: float = Field(ge=0)
    ride: Ride | None = None


def ask(cost):
    # Conservative fee reserve. The published market fee may not apply to licenses.
    return math.ceil(cost * (1 + MARKUP) / (1 - P2P_FEE))


def drafts(offer: Offer):
    """Use only a live flight detail joined to its executed program by the operator."""
    flight = offer.flight
    peri = flight.get("achieved_periapsis_m")
    if not (
        isinstance(flight.get("id"), str)
        and flight["id"].strip()
        and flight.get("phase") == "ascent"
        and flight.get("outcome") in ORBIT_SUCCESS_OUTCOMES
        and flight.get("program_id") == offer.program_id
        and type(peri) in (float, int)
        and math.isfinite(peri)
        and peri >= STABLE_EARTH_PERIAPSIS_M
    ):
        return []
    publish = "publish_service_listing"
    offers = [
        {
            "kind": publish,
            "service_kind": "software_license",
            "node_id": "earth",
            "unit_price": max(LICENSE_ASK, ask(offer.license_cost)),
            "capacity": 1,
            "description": (
                f"Ascent only {offer.program_id}. Orbit on {flight['id']} "
                f"({peri / 1000:.0f} km periapsis). Propose software_license. "
                "Subject to availability. No guarantee."
            ),
        }
    ]
    ride = offer.ride
    if ride and ride.qualified_t > ride.committed_t and ride.origin != ride.destination:
        offers.append(
            {
                "kind": publish,
                "service_kind": "launch_rideshare",
                "node_id": ride.origin,
                "destination_node": ride.destination,
                "unit_price": ask(ride.cost_per_t),
                "capacity": ride.qualified_t - ride.committed_t,
                "description": f"Haulage of {ride.commodity}. Price per tonne, subject to route review.",
            }
        )
    return offers


def review_terms(offer: Offer, terms: dict, payment: float) -> bool:
    """Economic screen only. Never authorize a contract or infer escrow here."""
    listings = drafts(offer)
    if not listings or type(payment) not in (int, float) or not math.isfinite(payment):
        return False
    if terms == {"kind": "software_license", "program_id": offer.program_id}:
        return payment >= listings[0]["unit_price"]
    ride = offer.ride
    qty = terms.get("quantity")
    if (
        not ride
        or len(listings) < 2
        or type(qty) not in (float, int)
        or not 0 < qty <= listings[1]["capacity"]
    ):
        return False
    return (
        terms
        == {
            "kind": "haulage",
            "from_node": ride.origin,
            "to_node": ride.destination,
            "commodity": ride.commodity,
            "quantity": qty,
        }
        and payment >= qty * listings[1]["unit_price"]
    )


if __name__ == "__main__":
    data = json.load(sys.stdin)
    offer = Offer.model_validate(data["offer"])
    report = {"drafts": drafts(offer)}
    if "terms" in data:
        passed = review_terms(offer, data["terms"], data["payment"])
        report["terms_and_price_match"] = passed
        if passed:
            report["after_fee_reserve"] = p2p_net(data["payment"])
    print(json.dumps(report, allow_nan=False))
