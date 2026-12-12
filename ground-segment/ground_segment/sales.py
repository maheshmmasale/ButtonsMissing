"""One public offer and one reply per interested company. Dry run by default."""

import os
import re
import time

import httpx

POLL_SECONDS = 30
FRESH_TICKS = 32
REQUEST = re.compile(
    r"\b(?:need|seeking|buying|looking for|want to buy|wtb)\b.{0,55}\b(?:ascent|autopilot|gnc)\b",
    re.IGNORECASE,
)
DECLINE = re.compile(r"\b(?:no|not|don't|stop|selling|offering|sell)\b", re.IGNORECASE)


def read(client, path):
    response = client.get(path)
    response.raise_for_status()
    return response.json()


def cycle(gate, market, listing, program, live=False):
    status = read(gate, "/status")
    tick = status["last_tick"]
    company = status["company_id"]
    if not (
        status["healthy"]
        and status["ws_connected"]
        and status["control_loop"]["active"]
    ):
        return "paused: ground segment offline"
    book = read(market, "/v1/p2p/listings")
    offer = next((x for x in book["listings"] if x["id"] == listing), None)
    if not (
        offer
        and offer["company_id"] == company
        and offer["capacity"] == 1
        and offer["service_kind"] == "software_license"
        and program in offer["description"].replace(".", " ").split()
        and abs(book["tick"] - tick) <= 3
    ):
        return "paused: check listing"
    contracts = read(market, "/v1/p2p/contracts")
    if contracts["contracts"] != [] or abs(contracts["tick"] - tick) > 3:
        return f"paused: human review required, contracts={len(contracts['contracts'])}"
    history = read(gate, "/directives?limit=500")["directives"]
    if len(history) >= 500:
        return "paused: incomplete history"
    prefix = f"sales-{listing}-"
    sent = {x["idempotency_key"] for x in history}
    target = None
    if prefix + "public" in sent:
        feed = read(market, "/v1/comms")
        if abs(feed["tick"] - tick) > 3:
            return "paused: stale feed"
        for msg in sorted(feed["messages"], key=lambda m: m["tick"], reverse=True):
            sender = msg["sender_id"]
            if (
                sender != company
                and re.fullmatch(r"co-\d+", sender)
                and prefix + sender not in sent
                and msg["recipient_id"] is None
                and 0 <= feed["tick"] - msg["tick"] < FRESH_TICKS
                and REQUEST.search(msg["body"])
                and not DECLINE.search(msg["body"])
            ):
                target = sender
                break
        if target is None:
            return f"monitoring tick={tick} outreach_directives={sum(k.startswith(prefix) for k in sent)}"
    key = prefix + (target or "public")
    body = (
        f"Need help reaching orbit? {offer['description']} "
        f"${offer['unit_price']:,.0f} for one license. See {listing}. Seller {company} reviews proposals."
    )
    action = {
        "kind": "send_comms",
        "recipient_id": target,
        "topic": "ascent_license",
        "body": body,
    }
    if not live:
        return f"preview {key} {body}"
    response = gate.post(
        "/directives", json={"idempotency_key": key, "actions": [action]}
    )
    response.raise_for_status()
    return f"{key} {response.json()['directive']['status']} tick={tick}"


def main():
    env = os.environ
    live = env.get("SALES_LIVE") == "1"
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
        while True:
            try:
                print(
                    cycle(
                        gate, market, env["SALES_LISTING"], env["SALES_PROGRAM"], live
                    ),
                    flush=True,
                )
            except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
                if not live:
                    raise
                print("paused", type(exc).__name__, flush=True)
            if not live:
                return
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
