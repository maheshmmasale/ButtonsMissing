"""Append every company stream packet to a JSONL file. Read-only, $0 endpoints only.

The server keeps only the last 16 ticks, so anything not saved here is gone.

    export SR_SERVER_URL=https://<match server>     # from Discord
    export SR_TOKEN=sr-...                          # never printed or written to disk
    python3 -m economy.recorder

Uses WS /ws/company/stream when the `websockets` package is installed
(`pip install websockets`); otherwise falls back to polling the free HTTP cursor
GET /v1/company/stream, which returns the same packets.

Output: data/stream.jsonl, one packet per line, plus "_epoch", "_recv_ts" and
"_flag" (true for telemetry_pulse, order_fill, event). Cursor: data/stream_cursor.json.
"""
import asyncio
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
FLAGGED = {"telemetry_pulse", "order_fill", "event"}
CONTROL = {"hello", "stream_lagged"}  # control frames carry no seq


def base_url() -> str:
    url = os.environ.get("SR_SERVER_URL", "").strip().rstrip("/")
    if not url:
        sys.exit("SR_SERVER_URL is not set (match server URL from Discord).")
    return url if "://" in url else "https://" + url


def api(method: str, path: str) -> dict:
    token = os.environ.get("SR_TOKEN", "")
    if not token:
        sys.exit("SR_TOKEN is not set.")
    req = urllib.request.Request(base_url() + path, method=method, headers={
        "Authorization": f"Bearer {token}", "X-Spacerace-Source": "custom"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


class Recorder:
    def __init__(self, data_dir: Path = DATA):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.out = data_dir / "stream.jsonl"
        self.cursor_file = data_dir / "stream_cursor.json"
        c = json.loads(self.cursor_file.read_text()) if self.cursor_file.exists() else {}
        self.epoch, self.last_seq = c.get("stream_epoch"), c.get("last_seq", 0)

    def _save_cursor(self):
        self.cursor_file.write_text(json.dumps({"stream_epoch": self.epoch, "last_seq": self.last_seq}))

    def check_epoch(self, epoch, latest_seq):
        """Server restart = new epoch or a latest_seq behind ours. Restart the cursor from 0."""
        if epoch is None:
            return
        if self.epoch is not None and (epoch != self.epoch or (latest_seq is not None and latest_seq < self.last_seq)):
            print(f"!! stream epoch reset {self.epoch}->{epoch}; cursor back to 0. "
                  "State may need ONE manual resync (billed); not done automatically.", flush=True)
            self.last_seq = 0
        self.epoch = epoch
        self._save_cursor()

    def write(self, packets: list[dict]) -> int:
        """Append new packets (deduplicated by seq within the epoch). Returns count written."""
        n = 0
        with self.out.open("a") as f:
            for p in packets:
                seq = p.get("seq")
                if seq is None or seq <= self.last_seq:
                    continue
                flag = p.get("kind") in FLAGGED
                f.write(json.dumps({**p, "_epoch": self.epoch, "_recv_ts": time.time(), "_flag": flag}) + "\n")
                self.last_seq = seq
                n += 1
                if flag and p["kind"] != "telemetry_pulse":
                    print(f"** {p['kind']} tick={p.get('tick')} {json.dumps(p.get('data'))[:200]}", flush=True)
                elif flag:
                    d = p.get("data", {})
                    print(f"tick {d.get('tick')} cash={d.get('cash')} debt={d.get('credit_debt')}", flush=True)
        if n:
            self._save_cursor()
        return n

    def backfill(self) -> int:
        """Free HTTP cursor read; loops while the server says there is more."""
        total = 0
        while True:
            r = api("GET", f"/v1/company/stream?after_seq={self.last_seq}&limit=1000")
            self.check_epoch(r.get("stream_epoch"), r.get("latest_seq"))
            if r.get("buffer_evicted_before_seq") is not None:
                print(f"!! gap: packets before seq {r['buffer_evicted_before_seq']} were evicted", flush=True)
            total += self.write(r.get("packets", []))
            if not r.get("has_more"):
                return total


def run_http(rec: Recorder, interval: float = 2.0):
    # shortcut: polls every 2 s instead of pushing; fine for recording, upgrade to WS for sub-tick latency
    print("recording via HTTP cursor (install `websockets` for the push stream)", flush=True)
    while True:
        try:
            rec.backfill()
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            print(f"poll failed: {e}", flush=True)
        time.sleep(interval)


async def run_ws(rec: Recorder):
    import websockets
    delays = [0.5, 1, 2, 5]
    attempt = 0
    while True:
        try:
            ticket = api("POST", "/v1/company/ws-ticket")["ticket"]  # 60 s, single use
            ws_base = base_url().replace("https://", "wss://").replace("http://", "ws://")
            async with websockets.connect(f"{ws_base}/ws/company/stream?ticket={ticket}&after_seq={rec.last_seq}") as ws:
                print("recording via WebSocket", flush=True)
                attempt = 0
                async for raw in ws:
                    p = json.loads(raw)
                    if p.get("kind") == "hello":
                        rec.check_epoch(p.get("stream_epoch"), p.get("latest_seq"))
                        if p.get("buffer_evicted_before_seq") is not None:
                            print(f"!! gap: packets before seq {p['buffer_evicted_before_seq']} were evicted", flush=True)
                    elif p.get("kind") == "stream_lagged":
                        rec.backfill()
                    else:
                        rec.write([p])
        except (OSError, urllib.error.URLError, websockets.WebSocketException, json.JSONDecodeError, KeyError) as e:
            print(f"disconnected: {e}", flush=True)
        await asyncio.sleep(delays[min(attempt, len(delays) - 1)])
        attempt += 1


if __name__ == "__main__":
    rec = Recorder()
    try:
        import websockets  # noqa: F401
    except ImportError:
        run_http(rec)
    else:
        asyncio.run(run_ws(rec))
