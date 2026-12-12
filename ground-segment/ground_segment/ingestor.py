"""16-tick WebSocket stream ingestor with ticket minting, epoch resets, and HTTP gap backfill."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any

import websockets

from .client import SpaceRaceClient, StateBudgetExceeded
from .config import Settings
from .db import GroundStore
from .log import log_event


@dataclass
class IngestorRuntimeState:
    mode: str = "initializing"
    ws_connected: bool = False
    reconnect_count: int = 0
    packets_ingested_session: int = 0
    last_packet_monotonic: float | None = None
    last_error: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class StreamIngestor:
    """Persistent ingestor implementing Wire Protocol Section 4 reconnect state machine."""

    def __init__(
        self,
        settings: Settings,
        store: GroundStore,
        client: SpaceRaceClient,
        runtime: IngestorRuntimeState | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.client = client
        self.runtime = runtime or IngestorRuntimeState()

    async def bootstrap_static_caches(self) -> None:
        """Fetch /v1/company/whoami ($0) and /v1/catalog ($0) once on startup."""
        try:
            whoami = await self.client.get_whoami()
            self.store.set_cache("whoami", whoami)
            log_event(
                "ingestor",
                "whoami_loaded",
                company_id=whoami.get("company_id"),
                home_spaceport_id=whoami.get("home_spaceport_id"),
                cash_usd=whoami.get("cash_usd"),
            )
        except Exception as exc:
            log_event("ingestor", "whoami_failed", level="warning", error=str(exc))

        if self.store.get_cache("catalog") is None:
            try:
                catalog = await self.client.get_catalog()
                self.store.set_cache("catalog", catalog)
                log_event("ingestor", "catalog_cached")
            except Exception as exc:
                log_event("ingestor", "catalog_failed", level="warning", error=str(exc))

    async def backfill_http(self, epoch: int, after_seq: int) -> int:
        cursor = after_seq
        pages = 0
        count = 0
        while True:
            page = await self.client.get_stream_page(after_seq=cursor)
            pages += 1
            before = cursor
            for pkt in page.get("packets", []):
                if "seq" in pkt:
                    cursor = max(cursor, self.store.persist_packet(epoch, pkt))
                    count += 1
                    self.runtime.packets_ingested_session += 1
                    self.runtime.last_packet_monotonic = time.monotonic()
            if not page.get("has_more") or cursor == before:
                break  # caught up, or no progress (avoid spinning on a stuck cursor)
        log_event("ingestor", "http_backfill_complete", epoch=epoch, after_seq=after_seq, new_seq=cursor, packets=count, pages=pages)
        return cursor

    async def handle_frame(self, msg: dict[str, Any], epoch: int, last_seq: int) -> tuple[int, int]:
        kind = msg.get("kind")

        if kind == "hello":
            srv_epoch = int(msg.get("stream_epoch", 0))
            latest_seq = int(msg.get("latest_seq", 0))
            min_avail = msg.get("min_available_seq")
            current_tick = int(msg.get("current_tick", 0))
            company_id = str(msg.get("company_id") or "")
            spaceport_id = str(msg.get("home_spaceport_id") or "")

            self.store.update_hello_metadata(company_id, spaceport_id, current_tick)

            if srv_epoch != epoch or latest_seq < last_seq:
                log_event(
                    "ingestor",
                    "epoch_reset_detected",
                    level="warning",
                    old_epoch=epoch,
                    new_epoch=srv_epoch,
                    old_seq=last_seq,
                    srv_latest_seq=latest_seq,
                )
                self.store.reset_epoch(
                    new_epoch=srv_epoch,
                    current_tick=current_tick,
                    company_id=company_id,
                    home_spaceport_id=spaceport_id,
                )
                try:
                    cold_state = await self.client.get_cold_recovery_state()
                    self.store.set_cache("cold_recovery_state", cold_state)
                except StateBudgetExceeded as exc:
                    log_event("ingestor", "cold_recovery_skipped", level="warning", error=str(exc))
                except Exception as exc:
                    log_event("ingestor", "cold_recovery_failed", level="warning", error=str(exc))

                new_seq = await self.backfill_http(srv_epoch, 0)
                return srv_epoch, new_seq

            evicted_before = msg.get("buffer_evicted_before_seq")
            if (evicted_before is not None and last_seq > 0 and int(evicted_before) > last_seq + 1) or (
                min_avail is not None and last_seq > 0 and int(min_avail) > last_seq + 1
            ):
                self.store.record_eviction_gap()
                log_event(
                    "ingestor",
                    "stream_eviction_gap",
                    level="error",
                    stored_seq=last_seq,
                    min_available_seq=min_avail,
                    buffer_evicted_before_seq=evicted_before,
                )

            log_event(
                "ingestor",
                "ws_hello_ok",
                epoch=srv_epoch,
                stored_seq=last_seq,
                latest_seq=latest_seq,
                current_tick=current_tick,
            )
            return srv_epoch, last_seq

        if kind == "stream_lagged":
            log_event("ingestor", "stream_lagged", level="warning", epoch=epoch, last_seq=last_seq)
            new_seq = await self.backfill_http(epoch, last_seq)
            return epoch, new_seq

        if "seq" in msg:
            persisted_seq = self.store.persist_packet(epoch, msg)
            self.runtime.packets_ingested_session += 1
            self.runtime.last_packet_monotonic = time.monotonic()
            return epoch, max(last_seq, persisted_seq)

        return epoch, last_seq

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        if not self.settings.has_spacerace_credentials:
            self.runtime.mode = "standby_awaiting_credentials"
            log_event(
                "ingestor",
                "standby_mode",
                level="warning",
                hint="Set SPACERACE_API_URL and SPACERACE_API_TOKEN to start live ingestion.",
            )
            while stop_event is None or not stop_event.is_set():
                await asyncio.sleep(2.0)
            return

        self.runtime.mode = "bootstrapping"
        await self.bootstrap_static_caches()

        cursor = self.store.get_cursor()
        epoch = int(cursor["stream_epoch"])
        last_seq = int(cursor["last_seq"])
        backoff = 0.5
        self.runtime.mode = "streaming"

        while stop_event is None or not stop_event.is_set():
            try:
                ticket = await self.client.mint_ws_ticket()
                ws_url = f"{self.settings.ws_base_url}/ws/company/stream?ticket={ticket}&after_seq={last_seq}"
                if self.settings.spacerace_site_gate:
                    ws_url += f"&gate={self.settings.spacerace_site_gate}"

                async with websockets.connect(
                    ws_url,
                    ping_interval=20,
                    ping_timeout=20,
                    max_size=16 * 1024 * 1024,
                ) as ws:
                    self.runtime.ws_connected = True
                    self.runtime.last_error = ""
                    backoff = 0.5
                    log_event("ingestor", "ws_connected", after_seq=last_seq)

                    async for raw in ws:
                        if stop_event is not None and stop_event.is_set():
                            break
                        msg = json.loads(raw)
                        epoch, last_seq = await self.handle_frame(msg, epoch, last_seq)

            except asyncio.CancelledError:
                self.runtime.ws_connected = False
                raise
            except Exception as exc:
                self.runtime.ws_connected = False
                self.runtime.reconnect_count += 1
                self.runtime.last_error = str(exc)
                log_event(
                    "ingestor",
                    "ws_reconnecting",
                    level="warning",
                    backoff_s=backoff,
                    reconnect_count=self.runtime.reconnect_count,
                    error=str(exc),
                )
                await asyncio.sleep(backoff)
                backoff = min(5.0, backoff * 2.0)
            finally:
                self.runtime.ws_connected = False
