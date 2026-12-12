"""One-screen status to paste into Discord or a ticket. Reads local files only, no API calls.

    python3 -m economy.report            (from economy/)

Position, what the last ten minutes cost, and where that leads by match end if nothing changes.
"""
import json
import time

from .payback import DATA, MATCH_TICKS

WINDOW_S = 600


def rows(name: str) -> list[dict]:
    path = DATA / name
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def report() -> str:
    pulses = [(r["recv_ts"], r["packet"]["tick"], r["packet"]["data"]) for r in rows("stream.jsonl")
              if r["packet"]["kind"] == "telemetry_pulse" and r["packet"]["data"].get("cash") is not None]
    boards = [b for b in rows("leaderboard.jsonl") if (b.get("row") or {}).get("score")]
    if not pulses:
        return "No telemetry recorded yet: start `python3 -m economy.recorder`."
    now_ts, tick, last = pulses[-1]
    age = time.time() - now_ts
    recent = [p for p in pulses if p[0] >= now_ts - WINDOW_S]
    first_ts, first_tick, first = recent[0]
    ticks, secs = max(1, tick - first_tick), max(1.0, now_ts - first_ts)
    d_cash = last["cash"] - first["cash"]
    per_tick, left = d_cash / ticks, max(0, MATCH_TICKS - tick)
    s_per_tick = secs / ticks
    out = [f"ButtonsMissing economy status, tick {tick} of {MATCH_TICKS} ({left * s_per_tick / 3600:.1f} h of real time left)"
           + (f"  [STALE: last packet {age:.0f}s ago]" if age > 30 else ""),
           f"Cash ${last['cash']:,.0f}, debt ${last.get('credit_debt') or 0:,.0f}."]
    if boards:
        b, sc = boards[-1], boards[-1]["row"]["score"]
        old = next((x for x in boards if x["recv_ts"] >= b["recv_ts"] - WINDOW_S), boards[0])
        out.append(f"NEV ${sc['net_economic_value']:,.0f}, rank {b['row']['rank']} of {b['teams']} "
                   f"(was {old['row']['rank']} about {(b['recv_ts'] - old['recv_ts']) / 60:.0f} min ago).")
        parts = {k: sc.get(k) for k in ("fleet_value", "infrastructure_value", "inventory_value", "escrowed_cash",
                                        "earth_pads_and_boosters_value") if sc.get(k)}
        out.append("NEV beyond cash: " + (", ".join(f"{k} ${v:,.0f}" for k, v in parts.items()) or "nothing"))
        out.append(f"Paid for metered state pulls so far: ${sc.get('dsn_downlink_cost', 0):,.0f}; "
                   f"revenue so far: power ${sc.get('beamed_power_revenue_usd', 0):,.0f}, compute ${sc.get('orbital_compute_revenue_usd', 0):,.0f}.")
    out.append(f"Last {secs / 60:.0f} min: cash {d_cash:+,.0f} ({per_tick:+,.0f} per tick, {d_cash / secs * 60:+,.0f} per minute).")
    if per_tick < 0:
        out.append(f"If that rate holds to match end: another ${-per_tick * left:,.0f} gone, cash about ${last['cash'] + per_tick * left:,.0f}.")
    asm = last.get("assemblies") or []
    off_pad = [a for a in asm if not str(a.get("node_id", "")).startswith("earth")]
    out.append(f"Assemblies: {len(asm)}, off Earth: {len(off_pad)}, in transit: {last.get('in_transit_count', 0)}.")
    return "\n".join(out)


if __name__ == "__main__":
    print(report())
