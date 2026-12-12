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
}
SLOT_TICKS = 2


async def sample(store, client, epoch, source):
    path, field = SOURCES[source]
    data = await client._request_safe("GET", "/v1/" + path, allow_retry=False)
    if type(data.get("tick")) is not int or not isinstance(
        data.get(field), dict if source == "macro" else list
    ):
        raise ValueError("unexpected market response")
    if store.get_cursor()["stream_epoch"] == epoch:
        store.record_market(epoch, source, data)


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
