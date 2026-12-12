"""Read-only history. One public request per two stream ticks, no catch-up bursts."""

import asyncio

from astrokit.wire import retry_delay

from .client import SpaceRaceAPIError
from .log import log_event

SOURCES = {
    "macro": ("market/macro", "macro_economy"),
    "rfps": ("rfps", "rfps"),
    "listings": ("p2p/listings", "listings"),
    "leaderboard": ("leaderboard", "leaderboard"),
    "comms": ("comms", "messages"),
    # Audit additions on #26. Payload shape not documented here: only the container is unchecked.
    "orderbook": ("market/orderbook", None),
    "contracts": ("p2p/contracts", None),
}
SLOT_TICKS = 2


async def sample(store, client, epoch, source):
    path, field = SOURCES[source]
    data = await client._request_safe("GET", "/v1/" + path, allow_retry=False)
    if field is None:  # orderbook/contracts: stamp with the stream tick if the server omits one
        if not isinstance(data, dict):
            raise ValueError("unexpected market response")
        if type(data.get("tick")) is not int:
            data = {**data, "tick": store.get_cursor()["last_tick"]}
    elif type(data.get("tick")) is not int or not isinstance(
        data.get(field), dict if source == "macro" else list
    ):
        raise ValueError("unexpected market response")
    if store.get_cursor()["stream_epoch"] == epoch:
        if source == "rfps":
            announce_new_rfps(store, data)
        store.record_market(epoch, source, data)


def announce_new_rfps(store, data):
    """Log every RFP id that was not in the previous sample (issue 95). Bid windows are short and most RFPs
    drew 0 bids, so a new one is worth a loud line. The first sample of an epoch is the baseline, not news."""
    last = store.market_history("rfps")
    if not last:
        return
    seen = {r["id"] for r in last[0]["payload"]["rfps"]}
    for r in data["rfps"]:
        if r["id"] not in seen:
            log_event(
                "market",
                "rfp_released",
                level="warning",
                tick=data["tick"],
                rfp_id=r["id"],
                rfp_kind=r.get("kind"),
                ceiling=r.get("payout"),
                release_tick=r.get("release_tick"),
                bid_deadline_tick=r.get("bid_deadline_tick"),
                deliver_by_tick=r.get("deadline_tick"),
                ticks_to_bid=(r.get("bid_deadline_tick") or data["tick"]) - data["tick"],
            )


async def poll_market(store, client):
    previous = None
    while True:
        await asyncio.sleep(1)
        source = None
        try:
            cursor = store.get_cursor()
            epoch, tick = cursor["stream_epoch"], cursor["last_tick"]
            slot = tick // SLOT_TICKS
            if tick <= 0 or previous == (epoch, slot):
                continue
            previous = epoch, slot
            source = tuple(SOURCES)[slot % len(SOURCES)]
            if not store.market_history(source, slot * SLOT_TICKS):
                await sample(store, client, epoch, source)
        except Exception as exc:  # noqa: BLE001 - isolate poller from storage and network failures
            log_event(
                "market",
                "sample_failed",
                level="warning",
                source=source,
                error=type(exc).__name__,
            )
            if isinstance(exc, SpaceRaceAPIError) and exc.status_code == 429:
                await asyncio.sleep(retry_delay(0, exc.retry_after, delays=(5,)))


def market_brief(store, tick):
    """Read-only facts for the strategy worker. Exclude raw player text and expired offers."""
    from astrokit.economy import RFP_BOND_FRAC

    brief = {}
    for source in ("rfps", "macro", "listings"):
        rows = store.market_history(source)
        if not rows or not 0 <= tick - rows[0]["tick"] <= SLOT_TICKS * len(SOURCES):
            continue
        data = rows[0]["payload"]
        if source == "rfps":
            facts = [
                {
                    "id": r["id"],
                    "closes": r["bid_deadline_tick"],
                    "bids": r["bid_count"],
                    **(
                        {"deliver_by": r["deadline_tick"]}
                        if "deadline_tick" in r
                        else {}
                    ),
                    "ceiling": r["payout"],
                    "bond_reserve": round(r["payout"] * RFP_BOND_FRAC, 2),
                }
                for r in data["rfps"]
                if r["release_tick"] <= tick < r["bid_deadline_tick"]
                and r.get("my_bid") is None
                and not r.get("winners")
                and not r.get("awarded_bidders")
                and r.get("auction_mode") == "reverse_auction"
            ]
            facts = sorted(facts, key=lambda r: r["closes"])[:8]
        elif source == "macro":
            facts = {
                k: {
                    "price": round(v["clearing_price_usd"], 2),
                    "supply_ratio": round(v["saturation_ratio"], 3),
                }
                for k, v in data["macro_economy"]["sectors"].items()
            }
        else:
            facts = {
                kind: sum(r["service_kind"] == kind for r in data["listings"])
                for kind in ("software_license", "launch_rideshare")
            }
        brief[source] = {"tick": data["tick"], "facts": facts}
    return brief
