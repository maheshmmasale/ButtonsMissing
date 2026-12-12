"""Record the company stream to JSONL for the economy dashboard. Free endpoints only.

    python3 -m economy.recorder          (from economy-ryan/; needs SR_API_URL, SR_API_TOKEN)

Reuses the team ingestor (astrokit/ground_segment): ticket -> WS -> seq-gap and
stream_lagged backfill over the free /v1/company/stream -> reconnect with backoff.
This file only adds a JSONL sink, whoami every 15 s and our leaderboard row every 60 s.

Endpoints used: ws-ticket, WS stream, /v1/company/stream, whoami, /v1/leaderboard,
/v1/catalog (once, cached). All are listed as $0 in /docs/protocol. State pulls are disabled by cold_resync="off"; the ingestor's shared
DsnBudget guard sits behind that and fails closed.

Writes to data/:
  stream.jsonl   {"recv_ts", "stream_epoch", "packet": <packet exactly as received>}
  whoami.jsonl   {"recv_ts", "whoami": {...}} every 15 s
  leaderboard.jsonl  our own row, every 60 s
  rivals.jsonl   top 5 rows (rank, name, NEV, off-Earth assets, contracts), every 60 s
  gaps.jsonl     permanent gaps (packets the server had already evicted)
  catalog.json   /v1/catalog, fetched once
  stream.db      the team ingestor's own SQLite store (its cursor lives here)
"""
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "astrokit"))

from ground_segment.config import Config  # noqa: E402
from ground_segment.http_api import SpaceRaceAPI  # noqa: E402
from ground_segment.ingestor import Ingestor  # noqa: E402

log = logging.getLogger("economy.recorder")


def load_dotenv(path: Path = Path(__file__).resolve().parents[2] / ".env"):
    """Load KEY=VALUE lines from the repo-root .env. Real env vars win. Values are never printed."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        value = value.strip()
        if value[:1] in ("'", '"'):
            value = value[1:].split(value[0])[0]   # quoted: keep what is inside the quotes
        else:
            value = value.split(" #")[0].strip()   # unquoted: drop a trailing comment
        if sep and key and not key.startswith("#"):
            os.environ.setdefault(key.strip(), value)


def make_config() -> Config:
    load_dotenv()
    url =os.environ.get("SR_API_URL") or os.environ.get("SPACERACE_API_URL")
    token = os.environ.get("SR_API_TOKEN") or os.environ.get("SPACERACE_API_TOKEN")
    if not url or not token:
        sys.exit("Set SR_API_URL and SR_API_TOKEN first.")
    DATA.mkdir(parents=True, exist_ok=True)
    # a URL pasted from chat can arrive as a markdown link "[https://x](https://x)" or "<https://x>"
    url = url.strip().lstrip("[<").split("]")[0].split(">")[0].rstrip("/")
    if "://" not in url:
        url = "https://" + url
    return Config.from_env(base_url=url, token=token, db_path=str(DATA / "stream.db"),
                           catalog_cache_path=str(DATA / "catalog.json"),
                           cold_resync="off")


def append(name: str, obj: dict):
    with (DATA / name).open("a") as f:
        f.write(json.dumps(obj) + "\n")


class JsonlIngestor(Ingestor):
    def _persist(self, epoch, pkt):
        new = super()._persist(epoch, pkt)
        if new:  # the store dedupes by (epoch, seq), so each packet is written once
            append("stream.jsonl", {"recv_ts": time.time(), "stream_epoch": epoch, "packet": pkt})
        return new

    def _gap(self, from_seq, to_seq, reason, detail=None):
        append("gaps.jsonl", {"recv_ts": time.time(), "stream_epoch": self.epoch,
                              "from_seq": from_seq, "to_seq": to_seq, "reason": reason})
        super()._gap(from_seq, to_seq, reason, detail)


def poll_loop(api: SpaceRaceAPI, whoami_s: float = 15.0, leaderboard_s: float = 60.0):
    """whoami every 15 s and our leaderboard row every 60 s (both $0 per /docs/protocol).
    A 429 doubles the whoami period (max 120 s); a success restores it."""
    period, next_board, company_id = whoami_s, 0.0, None
    while True:
        try:
            who = api.whoami()
            append("whoami.jsonl", {"recv_ts": time.time(), "whoami": who})
            company_id, period = who.get("company_id"), whoami_s
            if time.time() >= next_board:
                next_board = time.time() + leaderboard_s
                board = api.request("GET", "/v1/leaderboard")
                rows = board.get("leaderboard") or []
                # INFERRED: our row is the one that mentions our company_id somewhere
                mine = next((r for r in rows if company_id and company_id in json.dumps(r)), None)
                append("leaderboard.jsonl", {"recv_ts": time.time(), "tick": board.get("tick"),
                                             "teams": len(rows), "row": mine})
                # top 5 only: other teams' detail fields come back blanked, these are the ones that don't
                append("rivals.jsonl", {"recv_ts": time.time(), "tick": board.get("tick"), "top": [
                    {"rank": r.get("rank"), **{k: (r.get("score") or {}).get(k) for k in (
                        "company_id", "name", "net_economic_value",
                        "physical_off_earth_assets_value", "contracts_completed")}}
                    for r in rows[:5]]})
        except Exception as exc:  # keep the loop alive; the stream is the primary feed
            if getattr(exc, "status", None) == 429:
                period = min(120.0, period * 2)
            log.warning("poll failed (next whoami in %.0fs): %s", period, exc)
        time.sleep(period)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg = make_config()
    api = SpaceRaceAPI(cfg)
    try:
        api.catalog()  # free, cached on disk; the dashboard reads the file
    except Exception as exc:
        log.warning("catalog fetch failed: %s", exc)
    threading.Thread(target=poll_loop, args=(SpaceRaceAPI(cfg),), daemon=True).start()
    ing = JsonlIngestor(cfg, api=api)
    log.info("recording to %s", DATA / "stream.jsonl")
    try:
        ing.run()
    except KeyboardInterrupt:
        pass
    log.info("stopped: %s", ing.stats)
