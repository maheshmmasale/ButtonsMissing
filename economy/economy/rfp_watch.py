"""Beep when a new RFP is posted.

    python3 -m economy.rfp_watch            loop, one request per 50 s
    python3 -m economy.rfp_watch --once     one sample

Only calls GET /v1/rfps (public, $0). Never bids. Appends each RFP the first time
it is seen to data/rfps.jsonl; the first run records what exists without alerting.
"""
import json
import sys
import time

from .recorder import DATA, SpaceRaceAPI, append, make_config

BOND_FRAC = 0.10  # of the ask (wave_rfp_2400: ask 631,800 -> bond 63,180); shown on the ceiling, so an upper bound


def seen_ids() -> set | None:
    path = DATA / "rfps.jsonl"
    if not path.exists():
        return None
    return {json.loads(line)["rfp"]["id"] for line in path.read_text().splitlines()}


def describe(r: dict, tick: int) -> str:
    left = r["bid_deadline_tick"] - tick
    return (f"NEW RFP {r['id']}: {r.get('title')}\n"
            f"  {r.get('kind')} at {r.get('target_node')} | ceiling ${r['payout']:,.0f} | bond up to ${r['payout'] * BOND_FRAC:,.0f}\n"
            f"  {'bidding CLOSED' if left <= 0 else f'{left} ticks left to bid'} (closes tick {r['bid_deadline_tick']})"
            f" | deliver by tick {r.get('deadline_tick')} | {r.get('bid_count')} bids")


def sample(api: SpaceRaceAPI) -> list[str]:
    data = api.request("GET", "/v1/rfps")
    seen = seen_ids()
    alerts = []
    for r in data["rfps"]:
        if seen is None or r["id"] not in seen:
            append("rfps.jsonl", {"recv_ts": time.time(), "tick": data["tick"], "baseline": seen is None, "rfp": r})
            if seen is not None:
                alerts.append(describe(r, data["tick"]))
    print(f"{time.strftime('%H:%M:%S')} tick {data['tick']}: {len(data['rfps'])} RFPs, {len(alerts)} new", flush=True)
    return alerts


if __name__ == "__main__":
    api = SpaceRaceAPI(make_config())
    while True:
        try:
            for alert in sample(api):
                print("\a" + alert, flush=True)
        except Exception as exc:  # keep watching through network errors
            print("check failed:", exc, flush=True)
        if "--once" in sys.argv:
            break
        time.sleep(50)
