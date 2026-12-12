"""One-time snapshot of where the company starts. Read-only.

    export SR_API_URL=...  SR_API_TOKEN=...
    python3 -m economy.starting_state

Calls (both confirmed in /docs/protocol):
  GET /v1/company/whoami       $0, unmetered: cash_usd, net_economic_value, home spaceport
  GET /v1/company/telemetry    compact; free for 2 pulls per 16 ticks, billed after:
                               assemblies, inventories, pads, orders, contracts
It never calls the full GET /v1/company/state, and refuses to pull telemetry twice:
once data/starting_state.json exists it only reprints the saved copy.
"""
import json
import sys
import time

from .recorder import DATA, SpaceRaceAPI, make_config

OUT = DATA / "starting_state.json"
CREDIT_LINE_BASE = 1_000_000  # confirmed in docs; $2.5M after first Earth orbit


def find(obj, key):
    """First value for `key` anywhere in nested JSON (telemetry layout is not documented field by field)."""
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        obj = list(obj.values())
    if isinstance(obj, list):
        for v in obj:
            r = find(v, key)
            if r is not None:
                return r
    return None


def summarize(s: dict) -> str:
    who, tel = s["whoami"], s["telemetry"]
    cash = who.get("cash_usd")
    debt = find(tel, "credit_debt")  # INFERRED field name, taken from the telemetry_pulse schema
    lines = [
        f"tick                 {who.get('tick')}",
        f"real cash (cash_usd) {cash}",
        f"credit debt          {debt if debt is not None else 'not found in telemetry, read it from the first telemetry_pulse'}",
        f"undrawn credit line  {CREDIT_LINE_BASE - (debt or 0)}  (borrowing capacity, NOT cash and NOT in NEV)",
        f"NEV                  {who.get('net_economic_value')}",
        f"off-Earth assets     {who.get('physical_off_earth_assets_value')}",
        f"home spaceport       {who.get('home_spaceport_id')}  {json.dumps(who.get('home_spaceport'))[:300]}",
        f"telemetry sections   {sorted(tel) if isinstance(tel, dict) else type(tel).__name__}",
    ]
    for key in ("inventories", "assemblies", "pads"):
        lines.append(f"{key:20} {json.dumps(find(tel, key))[:600]}")
    return "\n".join(lines)


if __name__ == "__main__":
    if OUT.exists() and "--force" not in sys.argv:
        print(f"(saved copy from {OUT}; telemetry not pulled again. --force re-pulls and may be billed)\n")
        print(summarize(json.loads(OUT.read_text())))
        sys.exit()
    api = SpaceRaceAPI(make_config())
    snap = {"taken_at": time.time(), "whoami": api.whoami(), "telemetry": api.cold_snapshot("compact")[1]}
    DATA.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(snap, indent=1))
    print(summarize(snap))
