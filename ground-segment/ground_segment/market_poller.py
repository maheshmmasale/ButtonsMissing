"""Records $0 public market endpoints round-robin: 1 request per N ticks (default 2), so 7 sources => each every 14 ticks."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from .client import SpaceRaceAPIError, SpaceRaceClient
from .config import Settings
from .db import GroundStore
from .log import log_event


@dataclass
class MarketPollerRuntimeState:
    last_polled_tick: int | None = None
    polls: int = 0
    snapshots_written: int = 0
    errors: int = 0
    rate_limited: int = 0
    next_index: int = 0
    last_error: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class MarketPoller:
    """Polls sequentially (never in parallel) to respect the shared rate limit."""

    def __init__(
        self,
        settings: Settings,
        store: GroundStore,
        client: SpaceRaceClient,
        runtime: MarketPollerRuntimeState | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.client = client
        self.runtime = runtime or MarketPollerRuntimeState()

    def _sources(self) -> list[tuple[str, Any]]:
        return [
            ("macro", self.client.get_market_macro),
            ("rfps", self.client.get_rfps),
            ("listings", self.client.get_p2p_listings),
            ("leaderboard", self.client.get_leaderboard),
            ("comms", self.client.get_comms),
            ("orderbook", self.client.get_market_orderbook),
            ("contracts", self.client.get_p2p_contracts),
        ]

    def due(self, tick: int) -> bool:
        last = self.runtime.last_polled_tick
        return tick > 0 and (last is None or tick - last >= self.settings.market_poll_every_ticks)

    async def poll_once(self, tick: int) -> int:
        """Fetch the NEXT source in rotation (one request); a failure never blocks later sources."""
        sources = self._sources()
        source, fetch = sources[self.runtime.next_index % len(sources)]
        self.runtime.next_index = (self.runtime.next_index + 1) % len(sources)
        written = 0
        try:
            payload = await fetch()
            self.store.insert_market_snapshot(source, tick, payload)
            written = 1
        except Exception as exc:
            self.runtime.errors += 1
            self.runtime.last_error = f"{source}: {exc}"
            if isinstance(exc, SpaceRaceAPIError) and exc.status_code == 429:
                self.runtime.rate_limited += 1
            log_event("market_poller", "snapshot_failed", level="warning", source=source, tick=tick, error=str(exc))
        self.runtime.polls += 1
        self.runtime.snapshots_written += written
        self.runtime.last_polled_tick = tick
        log_event("market_poller", "poll_complete", tick=tick, source=source, written=written)
        return written

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        if not self.settings.has_spacerace_credentials:
            while stop_event is None or not stop_event.is_set():
                await asyncio.sleep(2.0)
            return
        while stop_event is None or not stop_event.is_set():
            try:
                tick = int(self.store.get_cursor().get("last_tick") or 0)
                if self.due(tick):
                    await self.poll_once(tick)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.runtime.errors += 1
                self.runtime.last_error = str(exc)
                log_event("market_poller", "loop_error", level="warning", error=str(exc))
            await asyncio.sleep(1.0)
