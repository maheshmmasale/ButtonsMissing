"""Record Earth's four demand sectors once a minute, to see which are getting crowded.

    python3 -m economy.market_watch            loop, one request per 60 s
    python3 -m economy.market_watch --once     one sample, then print the trend

Only calls GET /v1/market/macro (public market data, $0 per /docs/protocol 3.1).
Appends to data/macro.jsonl; economy.payback and economy.report pick it up.
Optional: nothing else depends on this running.
"""
import json
import sys
import time

from .recorder import DATA, SpaceRaceAPI, append, make_config


def sample(api: SpaceRaceAPI) -> dict:
    m = api.request("GET", "/v1/market/macro")
    row = {"recv_ts": time.time(), "tick": m.get("tick"), "sectors": m.get("sectors") or (m.get("macro_economy") or {}).get("sectors")}
    if not row["sectors"]:
        raise RuntimeError("no 'sectors' in /v1/market/macro response; keys: %s" % sorted(m))
    append("macro.jsonl", row)
    return row


def trend() -> str:
    """First vs latest sample per sector."""
    path = DATA / "macro.jsonl"
    if not path.exists():
        return "no samples yet"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    first, last = rows[0], rows[-1]
    mins = (last["recv_ts"] - first["recv_ts"]) / 60
    out = [f"{len(rows)} samples over {mins:.0f} min (ticks {first['tick']} to {last['tick']})"]
    for sid, s in last["sectors"].items():
        f = first["sectors"].get(sid, s)
        out.append(f"  {sid:22} price ${s['clearing_price_usd']:>10,.0f} ({s['clearing_price_usd'] - f['clearing_price_usd']:+,.0f})"
                   f"  crowding {s['saturation_ratio']:.0%} (was {f['saturation_ratio']:.0%})"
                   f"  world supply {s['tick_world_supply']:.1f} {s['unit_label']}/tick")
    return "\n".join(out)


if __name__ == "__main__":
    api = SpaceRaceAPI(make_config())
    while True:
        try:
            sample(api)
        except Exception as exc:  # optional feed: log and keep going
            print("sample failed:", exc, flush=True)
        if "--once" in sys.argv:
            break
        time.sleep(60)
    print(trend())
