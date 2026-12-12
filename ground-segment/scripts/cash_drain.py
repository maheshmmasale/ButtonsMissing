#!/usr/bin/env python3
"""Cash-drain watcher: charges per N-tick bucket from recorded telemetry_pulse.

Reads the ledger DB READ-ONLY (safe while the recorder is writing), compares
`cash` between consecutive ticks and reports, per bucket, how many charges hit
and how much they cost. With no actions queued, every cash decrease is DSN
overage (issue #4: ~$208 lumps = ~35 KB x $6000/MB, i.e. someone pulling
/v1/company/telemetry beyond the free allowance). Watch the count go to 0 once
the caller is found.

    python3 ground-segment/scripts/cash_drain.py [--db PATH] [--bucket 10] [--since-tick N]
    SPACERACE_LEDGER_DB=~/sr-recorder/data/ground_segment.db python3 .../cash_drain.py

A bucket's charge count is round(total_drop / unit) where unit is the median
single-lump size (override with --unit); multiples within one tick (2-3 pulls)
therefore count as several charges. Cash INCREASES (revenue/refunds) are shown
separately and never offset charges.
"""
import argparse
import json
import os
import sqlite3
import statistics
import sys
import urllib.parse

DEFAULT_DB = os.path.expanduser("~/sr-recorder/data/ground_segment.db")


def read_cash(db_path, since_tick=0):
    uri = "file:%s?mode=ro" % urllib.parse.quote(os.path.abspath(db_path))
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        rows = conn.execute(
            "SELECT stream_epoch, tick, payload_json FROM stream_packets "
            "WHERE kind = 'telemetry_pulse' AND tick >= ? "
            "ORDER BY stream_epoch, seq", (since_tick,)).fetchall()
    finally:
        conn.close()
    out = {}
    for epoch, tick, payload in rows:
        cash = json.loads(payload).get("cash")
        if cash is not None:
            out[(epoch, tick)] = float(cash)      # last pulse of a tick wins
    return [(e, t, c) for (e, t), c in sorted(out.items())]


def drains(series):
    """[(tick, amount>0)] for every cash decrease between consecutive pulses,
    and [(tick, amount>0)] for increases."""
    down, up = [], []
    for (e0, t0, c0), (e1, t1, c1) in zip(series, series[1:]):
        if e0 != e1:
            continue                                # epoch reset: not comparable
        if c1 < c0 - 1e-6:
            down.append((t1, c0 - c1))
        elif c1 > c0 + 1e-6:
            up.append((t1, c1 - c0))
    return down, up


def estimate_unit(down):
    """Typical single-charge size: median of the drops below 1.6x the smallest."""
    if not down:
        return None
    lo = min(a for _, a in down)
    singles = [a for _, a in down if a < 1.6 * lo]
    return statistics.median(singles)


def buckets(down, up, size, unit):
    res = {}
    for tick, amt in down:
        b = res.setdefault(tick // size * size, [0, 0.0, 0.0])
        b[0] += max(1, round(amt / unit)) if unit else 1
        b[1] += amt
    for tick, amt in up:
        res.setdefault(tick // size * size, [0, 0.0, 0.0])[2] += amt
    return dict(sorted(res.items()))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", default=os.environ.get("SPACERACE_LEDGER_DB", DEFAULT_DB))
    ap.add_argument("--bucket", type=int, default=10, help="ticks per bucket")
    ap.add_argument("--since-tick", type=int, default=0)
    ap.add_argument("--unit", type=float, help="single-charge size in USD (default: estimated)")
    args = ap.parse_args(argv)
    series = read_cash(args.db, args.since_tick)
    if len(series) < 2:
        print("not enough telemetry_pulse rows in %s" % args.db)
        return 1
    down, up = drains(series)
    unit = args.unit or estimate_unit(down)
    first, last = series[0], series[-1]
    print("ticks %d..%d  cash %.2f -> %.2f  net %+.2f" % (first[1], last[1], first[2], last[2], last[2] - first[2]))
    print("single-charge unit: %s" % ("$%.2f" % unit if unit else "n/a (no charges)"))
    print("%-13s %8s %12s %12s" % ("ticks", "charges", "cost_usd", "cash_in_usd"))
    for start, (n, cost, gain) in buckets(down, up, args.bucket, unit).items():
        print("%5d-%-7d %8d %12.2f %12.2f" % (start, start + args.bucket - 1, n, cost, gain))
    total = sum(a for _, a in down)
    print("total: %d charges, $%.2f over %d ticks (%.2f $/tick)" % (
        sum(b[0] for b in buckets(down, up, args.bucket, unit).values()), total,
        last[1] - first[1], total / max(1, last[1] - first[1])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
