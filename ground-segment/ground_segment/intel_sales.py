"""One-shot catalog publication, then a single announcement after listing verification."""

import os
import re

import httpx

from .intel import PRICE, TOPICS
from .sales import DECLINE, read

PITCH = {
    "company": "Tracking rivals? Get one team’s rank, value and completed contract history",
    "sectors": "Comparing markets? Get sector price, supply and demand history",
    "asks": "Pricing services? Track lowest asks, seller IDs and listing counts for one category",
}


def promote(gate, market, catalog, url, live=False, *, recipient=None, topic=None):
    status = read(gate, "/status")
    seller = status["company_id"]
    tick = status["last_tick"]
    if not (
        status["healthy"]
        and status["ws_connected"]
        and status["control_loop"]["active"]
        and url.startswith("https://")
        and catalog["seller"] == seller
        and catalog["price_usd_per_query"] == PRICE
        and all(
            catalog["topics"][k]["samples"] >= 2
            and 0 <= tick - catalog["topics"][k]["last_tick"] <= 60
            for k in TOPICS
        )
    ):
        return "paused: check catalog or gate"
    book = read(market, "/v1/p2p/listings")
    deals = read(market, "/v1/p2p/contracts")
    if deals["contracts"] != [] or any(
        abs(tick - d["tick"]) > 3 for d in (book, deals)
    ):
        return "paused: review contracts or stale data"
    own = [x for x in book["listings"] if x["company_id"] == seller]
    ads = [x for x in own if url in x["description"]]
    if recipient is not None and not ads:
        return "paused: no live listing"
    if not ads:
        if len(own) >= 24:
            return "paused: listing limit"
        action = {
            "kind": "publish_service_listing",
            "service_kind": "survey_intel",
            "node_id": "earth",
            "unit_price": PRICE,
            "capacity": 1,
            "description": f"{url} ${PRICE}/query. Rank, sector or ask history. DM {seller} topic market_intel.",
        }
    else:
        ad = ads[0]
        if (
            len(ads) != 1
            or ad["service_kind"] != "survey_intel"
            or ad["unit_price"] != PRICE
            or ad["capacity"] <= 0
        ):
            return "paused: review existing offer"
        action = {
            "kind": "send_comms",
            "recipient_id": None,
            "topic": "market_intel",
            "body": f"Where is demand growing? ${PRICE} per report for sector prices and saturation, one team's rank and value history, or lowest asks by service. {url} DM {seller} topic market_intel for manual purchase. {ad['id']}",
        }
    key = f"bm-market-intel-{action['kind']}-v1"
    if recipient is not None:
        if (
            recipient == seller
            or not re.fullmatch(r"co-\d+", recipient)
            or topic not in PITCH
        ):
            return "paused: invalid target"
        board = read(market, "/v1/leaderboard")
        feed = read(market, "/v1/company/events")
        history = read(gate, "/directives?limit=500")["directives"]
        key = f"bm-market-intel-dm-{recipient}"
        if (
            len(history) >= 500
            or any(abs(tick - x["tick"]) > 3 for x in (board, feed))
            or not any(
                x["score"]["company_id"] == recipient for x in board["leaderboard"]
            )
            or any(
                m["sender_id"] == recipient
                and (m["recipient_id"] == seller or DECLINE.search(m["body"]))
                for m in feed["comms"]
            )
            or any(
                d["idempotency_key"] == key
                or any(
                    a.get("recipient_id") == recipient
                    and a.get("topic") in ("market_intel", "intel_review")
                    for a in d.get("actions", [])
                )
                for d in history
            )
        ):
            return "paused: stale, excluded or already contacted"
        action = {
            "kind": "send_comms",
            "recipient_id": recipient,
            "topic": "market_intel",
            "body": f"{PITCH[topic]} for ${PRICE}/query. {url} Reply market_intel with {topic} for manual review. Please wait before paying.",
        }
    if not live:
        return str(action)
    response = gate.post(
        "/directives", json={"idempotency_key": key, "actions": [action]}
    )
    response.raise_for_status()
    return (key, response.json()["directive"]["status"])


if __name__ == "__main__":
    env = os.environ
    url = env["INTEL_URL"].rstrip("/")
    with (
        httpx.Client(
            base_url=env["GROUND_SEGMENT_URL"],
            headers={"X-Internal-Key": env["INTERNAL_API_KEY"]},
        ) as gate,
        httpx.Client(
            base_url=env["SPACERACE_API_URL"],
            headers={"Authorization": "Bearer " + env["SPACERACE_API_TOKEN"]},
        ) as market,
    ):
        print(
            promote(
                gate,
                market,
                httpx.get(url + "/").raise_for_status().json(),
                url,
                env.get("SALES_LIVE") == "1",
                recipient=env.get("INTEL_RECIPIENT"),
                topic=env.get("INTEL_TOPIC"),
            )
        )
