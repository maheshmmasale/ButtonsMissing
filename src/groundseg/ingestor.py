"""Persistent WS /ws/company/stream ingestor (PROTOCOL_ICD section 4).

* mints a fresh 60 s ticket per connect, resumes with after_seq=<last persisted>
* hello: epoch change or latest_seq < stored -> record epoch transition, reset cursor, replay from 0
         buffer_evicted_before_seq -> record gap
* stream_lagged -> HTTP backfill loop until has_more == false
* reconnect backoff 0.5 -> 1 -> 2 -> 5 s
Run: python -m groundseg.ingestor   (or `gs ingest`)
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import ssl

import certifi
import websockets

from . import store
from .client import SpaceRaceClient
from .config import settings

log = logging.getLogger("ingestor")


def backfill(client: SpaceRaceClient, conn: sqlite3.Connection, epoch: int, after_seq: int) -> int:
    cursor = after_seq
    while True:
        page = client.stream_page(after_seq=cursor, limit=1000)
        if page.get("stream_epoch") is not None and int(page["stream_epoch"]) != epoch:
            log.warning("backfill saw epoch %s != %s; stopping", page["stream_epoch"], epoch)
            return cursor
        for pkt in page.get("packets", []):
            cursor = max(cursor, store.persist_packet(conn, epoch, pkt))
        if not page.get("has_more"):
            return cursor


def handle_hello(client: SpaceRaceClient, conn: sqlite3.Connection, msg: dict, epoch: int, last_seq: int) -> tuple[int, int]:
    srv_epoch = int(msg.get("stream_epoch", 0))
    if srv_epoch != epoch or int(msg.get("latest_seq", 0)) < last_seq:
        conn.execute("INSERT INTO epoch_log (old_epoch, new_epoch, note) VALUES (?,?,?)",
                     (epoch, srv_epoch, f"hello latest_seq={msg.get('latest_seq')} stored={last_seq}"))
        log.warning("epoch transition %s -> %s; replaying from 0", epoch, srv_epoch)
        epoch, last_seq = srv_epoch, 0
        store.set_cursor(conn, epoch, 0)
        last_seq = backfill(client, conn, epoch, 0)
    elif msg.get("buffer_evicted_before_seq") is not None:
        ev = int(msg["buffer_evicted_before_seq"])
        if ev > last_seq + 1:
            conn.execute("INSERT INTO gaps (stream_epoch, from_seq, evicted_before_seq) VALUES (?,?,?)", (epoch, last_seq, ev))
            log.error("GAP: packets %s..%s evicted before we saw them", last_seq + 1, ev - 1)
    return epoch, last_seq


async def run(db_path: str | None = None) -> None:
    cfg = settings()
    cfg.require_token()
    conn = store.connect(db_path or cfg.db_path)
    client = SpaceRaceClient(cfg, source="daemon")
    epoch, last_seq = store.get_cursor(conn)
    backoff = 0.5
    while True:
        try:
            ticket = await asyncio.to_thread(client.ws_ticket)
            url = f"{cfg.ws_url}/ws/company/stream?ticket={ticket}&after_seq={last_seq}"
            ssl_ctx = ssl.create_default_context(cafile=certifi.where()) if url.startswith("wss") else None
            async with websockets.connect(url, ssl=ssl_ctx, ping_interval=20, ping_timeout=20, max_size=32 * 2**20) as ws:
                backoff = 0.5
                log.info("connected epoch=%s after_seq=%s", epoch, last_seq)
                async for raw in ws:
                    msg = json.loads(raw)
                    kind = msg.get("kind")
                    if kind == "hello":
                        epoch, last_seq = await asyncio.to_thread(handle_hello, client, conn, msg, epoch, last_seq)
                    elif kind == "stream_lagged":
                        log.warning("stream_lagged skipped=%s; backfilling", msg.get("skipped"))
                        last_seq = await asyncio.to_thread(backfill, client, conn, epoch, last_seq)
                    elif "seq" in msg:
                        last_seq = max(last_seq, store.persist_packet(conn, epoch, msg))
        except Exception as exc:  # noqa: BLE001 - keep the ingestor alive no matter what
            log.warning("ingestor reconnecting in %.1fs (%s)", backoff, exc)
            await asyncio.sleep(backoff)
            backoff = min(5.0, backoff * 2)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(run())


if __name__ == "__main__":
    main()
