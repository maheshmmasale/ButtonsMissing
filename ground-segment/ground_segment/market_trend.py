"""Derived macro_trend: per-sector clearing-price and saturation slope (per tick) from recorded macro snapshots.

The /v1/market/macro schema is not documented in this repo, so extraction is tolerant: it accepts
{"sectors": {id: {...}}}, {"sectors": [{"sector": id, ...}]}, or a top-level dict/list of such rows, and reads
the first present numeric field among the aliases below. Adjust the aliases once a live payload is seen.
"""

from __future__ import annotations

from typing import Any

PRICE_KEYS = ("clearing_price", "clearing_price_usd", "price", "spot_price")
SATURATION_KEYS = ("saturation", "saturation_frac", "saturation_pct", "market_saturation")
ID_KEYS = ("sector", "sector_id", "id", "name")


def _num(row: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    for k in keys:
        v = row.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def extract_sector_points(payload: Any) -> dict[str, dict[str, float | None]]:
    container: Any = payload
    if isinstance(payload, dict):
        for key in ("sectors", "sector_demand", "demand"):
            if key in payload:
                container = payload[key]
                break
    rows: dict[str, dict[str, Any]] = {}
    if isinstance(container, dict):
        rows = {str(k): v for k, v in container.items() if isinstance(v, dict)}
    elif isinstance(container, list):
        for row in container:
            if isinstance(row, dict):
                sid = next((str(row[k]) for k in ID_KEYS if k in row), None)
                if sid:
                    rows[sid] = row
    out: dict[str, dict[str, float | None]] = {}
    for sid, row in rows.items():
        price, sat = _num(row, PRICE_KEYS), _num(row, SATURATION_KEYS)
        if price is not None or sat is not None:
            out[sid] = {"clearing_price": price, "saturation": sat}
    return out


def _slope(points: list[tuple[int, float]]) -> float | None:
    """Least-squares slope per tick; None if <2 distinct ticks."""
    n = len(points)
    if n < 2:
        return None
    mx = sum(t for t, _ in points) / n
    my = sum(v for _, v in points) / n
    den = sum((t - mx) ** 2 for t, _ in points)
    if den == 0:
        return None
    return sum((t - mx) * (v - my) for t, v in points) / den


def compute_macro_trend(snapshots: list[dict[str, Any]]) -> dict[str, Any]:
    """snapshots: macro rows from query_market_snapshots (any order), each with 'tick' and 'data'."""
    series: dict[str, dict[str, list[tuple[int, float]]]] = {}
    for snap in sorted(snapshots, key=lambda r: r["tick"]):
        for sid, vals in extract_sector_points(snap["data"]).items():
            s = series.setdefault(sid, {"clearing_price": [], "saturation": []})
            for field in ("clearing_price", "saturation"):
                if vals[field] is not None:
                    s[field].append((int(snap["tick"]), vals[field]))
    sectors = {}
    for sid, s in series.items():
        sectors[sid] = {
            f: {
                "latest": s[f][-1][1] if s[f] else None,
                "first_tick": s[f][0][0] if s[f] else None,
                "last_tick": s[f][-1][0] if s[f] else None,
                "slope_per_tick": _slope(s[f]),
                "samples": len(s[f]),
            }
            for f in ("clearing_price", "saturation")
        }
    return {"snapshots_used": len(snapshots), "sectors": sectors}
