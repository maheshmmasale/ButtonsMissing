"""Stream ingestor: WS /ws/company/stream -> SQLite (stdlib only).

State machine (/docs/protocol 4.1 + stream-ingestor cookbook):

  1. POST /v1/company/ws-ticket -> 60 s single-use wst-... ticket (fresh
     ticket for every connection attempt).
  2. Connect wss://<host>/ws/company/stream?ticket=wst-...&after_seq=<last>
     (after_seq=0 on first boot replays the whole 16-tick ring).
  3. hello (no seq):
       stream_epoch != stored epoch or latest_seq < stored last_seq
         -> record epoch transition, last_seq = 0, optional cold resync,
            HTTP backfill from after_seq=0;
       buffer_evicted_before_seq / min_available_seq beyond our cursor
         -> log the permanent gap (+ optional cold resync).
  4. Data envelopes {seq, tick, kind, data}: INSERT OR IGNORE keyed by
     (stream_epoch, seq), cursor advanced in the same transaction. A seq
     jump > last_seq + 1 triggers an HTTP backfill (configurable).
  5. stream_lagged -> GET /v1/company/stream?after_seq=<last_seq>&limit=1000
     looping while has_more.
  6. Disconnect -> capped exponential backoff 0.5 -> 1 -> 2 -> 5 s.

CLI (run from the repo root):
    python3 -m ground_segment.ingestor [--db PATH] [--max-seconds N] [-v]
"""
import argparse
import json
import logging
import sys
import time
import urllib.parse

from . import ws as wsmod
from .config import Config
from .http_api import ApiError, SpaceRaceAPI, StateBudgetExceeded
from .store import Store

log = logging.getLogger("ground_segment.ingestor")


class Ingestor:
    def __init__(self, config=None, api=None, store=None, connect=None,
                 sleep=None):
        self.config = config or Config.from_env()
        self.api = api or SpaceRaceAPI(self.config)
        self.store = store or Store(self.config.db_path)
        self.connect = connect or wsmod.connect
        self.sleep = sleep or time.sleep
        epoch, last = self.store.cursor()
        self.epoch = epoch            # None until the first hello
        self.last_seq = last
        self.backoff_i = 0
        self.ws = None
        self.stop_requested = False
        # observability (used by tests and logs)
        self.backfill_calls = []      # after_seq values of every HTTP page
        self.connect_urls = []
        self.stats = {"packets": 0, "new": 0, "dup": 0, "hello": 0,
                      "lagged": 0, "gaps": 0, "epoch_resets": 0,
                      "connections": 0}
        self.last_snapshot_tick = None
        if getattr(self.api, "tick_fn", 1) is None:
            self.api.tick_fn = lambda: self.store.latest_tick(self.epoch)

    # ----------------------------------------------------------- packets
    def _persist(self, epoch, pkt):
        new = self.store.persist_packet(epoch, pkt)
        self.stats["packets"] += 1
        self.stats["new" if new else "dup"] += 1
        self.last_seq = max(self.last_seq, int(pkt["seq"]))
        return new

    def backfill(self, after_seq):
        """HTTP gap recovery over the 16-tick ring, deduplicated by
        (stream_epoch, seq). Returns the new last_seq."""
        cursor = int(after_seq)
        for req_after, page in self.api.iter_stream_pages(cursor):
            self.backfill_calls.append(req_after)
            page_epoch = page.get("stream_epoch")
            if page_epoch is not None and self.epoch is not None and \
                    page_epoch != self.epoch:
                # server moved to a new epoch between hello and backfill
                log.warning("backfill page epoch %s != %s; resetting",
                            page_epoch, self.epoch)
                self._epoch_reset(page_epoch, page)
                return self.last_seq
            if self.epoch is None and page_epoch is not None:
                self.epoch = page_epoch
            evicted = page.get("buffer_evicted_before_seq")
            if evicted is not None and evicted > req_after + 1:
                self._gap(req_after, evicted, "evicted_backfill", page)
            for pkt in page.get("packets") or []:
                self._persist(self.epoch or 0, pkt)
        return self.last_seq

    def _gap(self, from_seq, to_seq, reason, detail=None):
        self.stats["gaps"] += 1
        log.warning("permanent gap epoch=%s seq %s..%s (%s)", self.epoch,
                    from_seq, to_seq, reason)
        detail = {k: v for k, v in (detail or {}).items() if k != "packets"}
        self.store.record_gap(self.epoch or 0, from_seq, to_seq, reason,
                              detail)
        self._cold_resync(reason)

    def _cold_resync(self, reason):
        mode = self.config.cold_resync
        if mode == "off":
            return
        tick = self.store.latest_tick(self.epoch)
        window = 32 if mode == "full" else 8   # stay inside the free quota
        if tick is not None and self.last_snapshot_tick is not None and \
                tick - self.last_snapshot_tick < window:
            log.info("skip cold resync (%s): last one at tick %s", reason,
                     self.last_snapshot_tick)
            return
        try:
            endpoint, snap = self.api.cold_snapshot(mode)
            self.store.record_snapshot(self.epoch, endpoint, snap)
            self.last_snapshot_tick = (snap or {}).get("tick", tick)
        except StateBudgetExceeded as exc:
            log.warning("cold resync skipped (%s): %s", reason, exc)
        except (ApiError, OSError) as exc:
            log.error("cold resync failed: %s", exc)

    def _epoch_reset(self, new_epoch, hello):
        self.stats["epoch_resets"] += 1
        log.warning("stream epoch %s -> %s (stored last_seq=%s); replaying "
                    "from 0", self.epoch, new_epoch, self.last_seq)
        self.store.record_epoch_transition(self.epoch, self.last_seq,
                                           new_epoch, hello)
        self.epoch, self.last_seq = new_epoch, 0
        self._cold_resync("epoch_reset")
        self.backfill(0)

    # ----------------------------------------------------------- frames
    def handle_message(self, msg):
        kind = msg.get("kind")
        if kind == "hello":
            self.stats["hello"] += 1
            self.backoff_i = 0
            srv_epoch = msg.get("stream_epoch", 0)
            latest = msg.get("latest_seq")
            if self.epoch is None and self.last_seq == 0:
                self.epoch = srv_epoch            # first boot
                self.store.set_cursor(self.epoch, 0)
            elif srv_epoch != self.epoch or (
                    latest is not None and latest < self.last_seq):
                self._epoch_reset(srv_epoch, msg)
                return
            evicted = msg.get("buffer_evicted_before_seq")
            min_avail = msg.get("min_available_seq")
            if evicted is not None and evicted > self.last_seq + 1:
                self._gap(self.last_seq, evicted, "evicted_hello", msg)
            elif min_avail is not None and self.last_seq > 0 and \
                    min_avail > self.last_seq + 1:
                self._gap(self.last_seq, min_avail, "min_available_hello",
                          msg)
        elif kind == "stream_lagged":
            self.stats["lagged"] += 1
            log.warning("stream_lagged skipped=%s; backfilling after_seq=%s",
                        msg.get("skipped"), self.last_seq)
            self.backfill(self.last_seq)
        elif "seq" in msg:
            seq = int(msg["seq"])
            if self.epoch is None:
                self.epoch = 0
            if self.config.backfill_on_seq_gap and self.last_seq and \
                    seq > self.last_seq + 1:
                log.warning("seq gap %s -> %s; backfilling", self.last_seq,
                            seq)
                self.backfill(self.last_seq)
            self._persist(self.epoch, msg)
        else:
            log.info("ignoring control frame %r", kind)

    # -------------------------------------------------------- connection
    def stream_url(self, ticket):
        q = urllib.parse.urlencode({"ticket": ticket,
                                    "after_seq": int(self.last_seq)})
        return "%s/ws/company/stream?%s" % (self.config.ws_base_url, q)

    def run_connection(self):
        """Mint a ticket, connect and pump frames until the socket closes."""
        tkt = self.api.mint_ws_ticket()
        ticket = tkt.get("ticket") if isinstance(tkt, dict) else None
        if not ticket:
            raise RuntimeError("ws-ticket response without ticket: %r" % tkt)
        url = self.stream_url(ticket)
        self.connect_urls.append(url)
        self.ws = self.connect(
            url, headers={"X-Spacerace-Source": self.config.source},
            timeout=self.config.http_timeout_s,
            max_message_bytes=self.config.ws_max_message_bytes)
        self.stats["connections"] += 1
        log.info("connected (epoch=%s after_seq=%s)", self.epoch,
                 self.last_seq)
        ping_iv = self.config.ws_ping_interval_s
        try:
            while not self.stop_requested:
                raw = self.ws.recv(timeout=ping_iv)
                if raw is None:
                    idle = time.monotonic() - self.ws.last_rx
                    if idle > ping_iv + self.config.ws_ping_timeout_s:
                        raise wsmod.ConnectionClosed(None, "keepalive timeout")
                    self.ws.ping(b"gs")
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    log.error("non-JSON frame dropped: %r", raw[:200])
                    continue
                if isinstance(msg, dict):
                    self.handle_message(msg)
        finally:
            if not self.ws.closed:
                self.ws.close(wait_s=0.5)

    def run(self, max_connections=None, max_seconds=None):
        """Reconnect forever (or until a limit) with capped backoff."""
        t0 = time.monotonic()
        attempts = 0
        while not self.stop_requested:
            if max_connections is not None and attempts >= max_connections:
                break
            if max_seconds is not None and time.monotonic() - t0 > max_seconds:
                break
            attempts += 1
            try:
                self.run_connection()
                reason = "closed"
            except wsmod.ConnectionClosed as exc:
                reason = "closed code=%s %s" % (exc.code, exc.reason)
            except (ApiError, wsmod.WebSocketError, OSError, RuntimeError,
                    ValueError) as exc:
                reason = "%s: %s" % (type(exc).__name__, exc)
            if self.stop_requested:
                break
            if max_connections is not None and attempts >= max_connections:
                break
            steps = self.config.ws_backoff_s
            delay = steps[min(self.backoff_i, len(steps) - 1)]
            self.backoff_i += 1
            log.warning("stream disconnected (%s); reconnecting in %.1fs",
                        reason, delay)
            self.sleep(delay)
        return self.stats


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m ground_segment.ingestor",
                                 description=__doc__.split("\n")[0])
    ap.add_argument("--db", help="SQLite path (default $SPACERACE_DB or "
                                 "ground_segment.db)")
    ap.add_argument("--max-seconds", type=float, default=None)
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    over = {"source": "custom"}
    if args.db:
        over["db_path"] = args.db
    cfg = Config.from_env(**over)
    if not cfg.token:
        print("SPACERACE_API_TOKEN is not set", file=sys.stderr)
        return 2
    ing = Ingestor(cfg)
    try:
        stats = ing.run(max_seconds=args.max_seconds)
    except KeyboardInterrupt:
        stats = ing.stats
    log.info("stopped: %s", stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
