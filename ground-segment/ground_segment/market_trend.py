"""Derived macro_trend: per-sector clearing-price and saturation slope (per tick) from recorded macro snapshots.

Source rows come from GroundStore.market_history("macro", ...): payload["macro_economy"]["sectors"][sector]
with clearing_price_usd and saturation_ratio (same fields market_brief reads).
"""

from __future__ import annotations

from typing import Any


def extract_sector_points(payload: Any) -> dict[str, dict[str, float | None]]:
    sectors = ((payload or {}).get("macro_economy") or {}).get("sectors") or {}
    out: dict[str, dict[str, float | None]] = {}
    for sid, row in sectors.items():
        if not isinstance(row, dict):
            continue
        price, sat = row.get("clearing_price_usd"), row.get("saturation_ratio")
        out[str(sid)] = {
            "clearing_price": float(price) if isinstance(price, (int, float)) else None,
            "saturation": float(sat) if isinstance(sat, (int, float)) else None,
        }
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
    """snapshots: rows from market_history("macro"), each with 'tick' and 'payload'."""
    series: dict[str, dict[str, list[tuple[int, float]]]] = {}
    for snap in sorted(snapshots, key=lambda r: r["tick"]):
        for sid, vals in extract_sector_points(snap["payload"]).items():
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
