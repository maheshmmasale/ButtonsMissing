"""One public offer per product and one reply per interested company. Dry run by default."""

import os
import re
import time

import httpx

from .intel import PRICE

# Qualification evidence applies only to this exact program (issues 45 and 108).
QUALIFIED_SURVIVAL = "edge-38545"
POLL_SECONDS = 30
FRESH_TICKS = 32
REQUEST = re.compile(
    r"\b(?:need|seeking|buying|looking for|want to buy|wtb|interested in|how (?:do i|to) buy)\b",
    re.IGNORECASE,
)
SURVIVAL = re.compile(
    r"\b(?:survival|step_site|debris|fdir|coolant|site autonomy|edge-\d+)\b",
    re.IGNORECASE,
)
ASCENT = re.compile(r"\b(?:ascent|gnc|mk-i|autopilot)\b", re.IGNORECASE)
DECLINE = re.compile(r"\b(?:no|not|don't|stop|selling|offering|sell)\b", re.IGNORECASE)


def read(client, path):
    response = client.get(path)
    response.raise_for_status()
    return response.json()


def standings(board, company, tick):
    if abs(board["tick"] - tick) > 3:
        return "rank=stale"
    scores = {
        row["rank"]: row["score"]["net_economic_value"] for row in board["leaderboard"]
    }
    own = next(
        row for row in board["leaderboard"] if row["score"]["company_id"] == company
    )
    rank = own["rank"]
    value = scores[rank]
    gaps = " ".join(
        f"gap{n}={max(0, scores[n] - value):.0f}" for n in (40, 10) if n in scores
    )
    return f"rank={rank}/{len(scores)} value={value:.0f} {gaps} completed={own['score']['contracts_completed']}"


def cycle(
    gate,
    market,
    listing,
    program,
    live=False,
    *,
    survival=None,
    prospect=None,
    intel_url=None,
):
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
    if abs(book["tick"] - tick) > 3:
        return "paused: stale listings"
    products = {"ascent": (listing, program)}
    if survival and survival[1] == QUALIFIED_SURVIVAL:
        products["survival"] = survival
    offers = {}
    for label, (lid, pid) in products.items():
        offer = next((x for x in book["listings"] if x["id"] == lid), None)
        if (
            offer
            and offer["company_id"] == company
            and offer["capacity"] >= 1
            and offer["service_kind"] == "software_license"
            and offer["unit_price"] > 0
            and re.search(r"\b" + re.escape(pid) + r"\b", offer["description"])
        ):
            offers[label] = offer
    board = read(market, "/v1/leaderboard")
    rank = standings(board, company, tick)
    contracts = read(market, "/v1/p2p/contracts")
    if contracts["contracts"] != [] or abs(contracts["tick"] - tick) > 3:
        return f"paused: {rank} human review required, contracts={len(contracts['contracts'])}"
    history = read(gate, "/directives?limit=500")["directives"]
    if len(history) >= 500:
        return "paused: incomplete history"
    sent = {
        x["idempotency_key"]
        for x in history
        if x["idempotency_key"].startswith("sales-")
    }
    feed = read(market, "/v1/company/events")
    if abs(feed["tick"] - tick) > 3:
        return "paused: stale feed"
    if (
        intel_url
        and prospect is None
        and any(
            a["company_id"] == company
            and a["service_kind"] == "survey_intel"
            and a["unit_price"] == PRICE
            and a["capacity"] > 0
            and intel_url in a["description"].split()
            for a in book["listings"]
        )
    ):
        for msg in reversed(feed["comms"]):
            sender = msg["sender_id"]
            key = f"intel-inquiry-{sender}"
            if (
                msg.get("topic") == "market_intel"
                and msg["recipient_id"] == company
                and sender != company
                and re.fullmatch(r"co-\d+", sender)
                and 0 <= feed["tick"] - msg["tick"] < FRESH_TICKS
                and not DECLINE.search(msg["body"])
                and not any(d["idempotency_key"] == key for d in history)
            ):
                action = {
                    "kind": "send_comms",
                    "recipient_id": sender,
                    "topic": "intel_review",
                    "body": f"Thanks for your inquiry. ${PRICE} per query for sector trends, company history or service asks. {intel_url} Please wait for human approval before paying. No charge yet.",
                }
                return submit(gate, live, key, action, rank, tick)
    if not offers:
        return "paused: check listing"
    chosen = None
    target = None
    if prospect is not None:
        # A reviewed one-off lead must never fall back to a public broadcast.
        score = next(
            (
                x["score"]
                for x in board["leaderboard"]
                if x["score"]["company_id"] == prospect
            ),
            None,
        )
        if (
            not score
            or prospect == company
            or not re.fullmatch(r"co-\d+", prospect)
            or abs(board["tick"] - tick) > 3
            or any(k.endswith("-" + prospect) for k in sent)
            or any(
                a.get("recipient_id") == prospect
                for d in history
                for a in d.get("actions", [])
                if a.get("kind") == "send_comms"
            )
            or any(
                m["sender_id"] == prospect and DECLINE.search(m["body"])
                for m in feed["comms"]
            )
        ):
            return "paused: excluded prospect"
        target = prospect
        if (
            score["earth_orbit_achieved"] is True
            and score["physical_off_earth_assets_value"] > 0
        ):
            chosen = "survival"
        elif score["earth_orbit_achieved"] is False:
            chosen = "ascent"
        if chosen not in offers:
            return "paused: no matching product"
    else:
        seen = set()
        for msg in sorted(feed["comms"], key=lambda m: m["tick"], reverse=True):
            sender = msg["sender_id"]
            if (
                sender == company
                or not re.fullmatch(r"co-\d+", sender)
                or sender in seen
                or msg["recipient_id"] not in (None, company)
                or not 0 <= feed["tick"] - msg["tick"] < FRESH_TICKS
                or any(k.endswith("-" + sender) for k in sent)
            ):
                continue
            seen.add(sender)
            text = msg["body"]
            if DECLINE.search(text) or not REQUEST.search(text):
                continue
            label = (
                "survival"
                if SURVIVAL.search(text)
                else "ascent"
                if ASCENT.search(text)
                else None
            )
            if label and label in offers:
                chosen = label
                target = sender
                break
    if chosen is None:
        chosen = next(
            (
                label
                for label, x in offers.items()
                if f"sales-{x['id']}-public" not in sent
            ),
            None,
        )
    if chosen is None:
        return f"monitoring tick={tick} {rank} outreach_directives={len(sent)}"
    offer = offers[chosen]
    listing, program = products[chosen]
    key = f"sales-{listing}-{target or 'public'}"
    pitch = (
        f"Protect your orbital base. {program} passed 4/4 simulator tests including debris, heat and cryogenic boil-off. No survival guarantee."
        if chosen == "survival"
        else f"Starter Mk-I ascent only. See {listing} for flight evidence. No flight guarantee."
    )
    if target:
        pitch = (
            "Need debris and heat protection? Our base controller passed 4/4 simulator tests. No survival guarantee."
            if chosen == "survival"
            else f"Planning a Starter Mk-I flight? {offer['description'].split('Propose')[0].strip()} No guarantee."
        )
    body = (
        f"{pitch} ${offer['unit_price']:,.0f}/license ({listing}). "
        f"Propose software_license {program} to {company} for human review."
    )
    action = {
        "kind": "send_comms",
        "recipient_id": target,
        "topic": f"{chosen}_license",
        "body": body,
    }
    return submit(gate, live, key, action, rank, tick)


def submit(gate, live, key, action, rank, tick):
    if not live:
        return f"preview {rank} {key} {action['body']}"
    response = gate.post(
        "/directives", json={"idempotency_key": key, "actions": [action]}
    )
    response.raise_for_status()
    return f"{rank} {key} {response.json()['directive']['status']} tick={tick}"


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
                        gate,
                        market,
                        env["SALES_LISTING"],
                        env["SALES_PROGRAM"],
                        live,
                        intel_url=env.get("INTEL_URL"),
                        prospect=env.get("SALES_PROSPECT"),
                        survival=(env["SURVIVAL_LISTING"], env["SURVIVAL_PROGRAM"])
                        if env.get("SURVIVAL_LISTING")
                        else None,
                    ),
                    flush=True,
                )
            except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
                if not live:
                    raise
                print("paused", type(exc).__name__, flush=True)
            if not live or env.get("SALES_PROSPECT"):
                return
            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
