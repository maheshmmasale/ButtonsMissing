"""Read-only mission-control snapshot + HTML renderer for the judge-facing /status page (issue #9).

Everything shown is derived from the ledger DB (stream_packets, flight_logs, action_receipts,
action_directives, kv_cache). Nothing is hand-typed: where the ledger cannot prove a value the
snapshot carries ``None`` and the page renders "n/a".

Only whitelisted, derived fields leave this module -- never raw payloads, settings, or tokens.
"""

from __future__ import annotations

import html
import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .db import GroundStore
from .launches import render_launches

# KARMAN_LINE_M is a display convention for "reached space", not a value from the game docs.
# STABLE_EARTH_PERIAPSIS_M is Earth's min_safe_peri = atm_top 110 km + 35 km (/docs/physics 4.3).
# ASSUMPTION: achieved_apoapsis_m / achieved_periapsis_m in flight_playback are altitudes above the
# surface; revisit once the live wire format is confirmed.
KARMAN_LINE_M = 100_000.0
STABLE_EARTH_PERIAPSIS_M = 145_000.0
# The server's verdict wins when flight_playback carries an outcome. ASSUMPTION: these are the
# success values (astrokit's twin uses "orbit"); the live enum is not yet confirmed.
ORBIT_SUCCESS_OUTCOMES = frozenset({"orbit", "success", "orbit_insertion", "orbit_achieved"})

_SECRET_RE = re.compile(r"(sr-[A-Za-z0-9_\-]{6,}|Bearer\s+\S+|sk-[A-Za-z0-9_\-]{8,}|ticket=[^&\s]+)")


def redact(text: Any, limit: int = 140) -> str:
    """Scrub token-shaped strings and truncate free text that came from the server or the swarm."""
    return _SECRET_RE.sub("[redacted]", str(text or ""))[:limit]


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ----------------------------------------------------------------------
# Milestone ladder: each rung is proven by a specific ledger row, or not shown as done.
# ----------------------------------------------------------------------

LADDER: list[tuple[str, str]] = [
    ("telemetry_live", "Telemetry stream recorded"),
    ("first_launch", "First launch attempt"),
    ("space_reached", "Reached space (apoapsis > 100 km)"),
    ("earth_orbit", "Stable Earth orbit (periapsis ≥ 145 km)"),
    ("booster_recovered", "Booster recovered"),
    ("off_earth_asset", "Asset operating off Earth"),
    ("first_revenue", "First revenue earned"),
]


@dataclass
class _Evidence:
    tick: int
    at: str
    source: str


@dataclass
class StatusTracker:
    """Incrementally scans telemetry for milestone evidence so each refresh stays cheap."""

    started_monotonic: float = field(default_factory=time.monotonic)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _scan_epoch: int = -1
    _scan_seq: int = -1
    _proven: dict[str, _Evidence] = field(default_factory=dict)

    _TELEMETRY_RUNGS = ("off_earth_asset", "first_revenue")

    def scan_telemetry(self, store: GroundStore) -> None:
        with self._lock:
            while any(k not in self._proven for k in self._TELEMETRY_RUNGS):
                rows = store._fetchall(
                    """
                    SELECT stream_epoch, seq, tick, payload_json, received_at
                      FROM stream_packets
                     WHERE kind = 'telemetry_pulse'
                       AND (stream_epoch > ? OR (stream_epoch = ? AND seq > ?))
                     ORDER BY stream_epoch ASC, seq ASC
                     LIMIT 1000
                    """,
                    (self._scan_epoch, self._scan_epoch, self._scan_seq),
                )
                if not rows:
                    return
                for row in rows:
                    self._scan_epoch, self._scan_seq = int(row["stream_epoch"]), int(row["seq"])
                    try:
                        data = json.loads(row["payload_json"])
                    except ValueError:
                        continue
                    ev = _Evidence(int(row["tick"]), row["received_at"], f"telemetry_pulse seq {row['seq']}")
                    if "first_revenue" not in self._proven and any(
                        (_num(data.get(k)) or 0) > 0
                        for k in ("beamed_power_revenue_usd", "orbital_compute_revenue_usd")
                    ):
                        self._proven["first_revenue"] = ev
                    if "off_earth_asset" not in self._proven and any(
                        not str(a.get("node_id", "earth_")).startswith("earth_") and not a.get("in_transit")
                        for a in (data.get("assemblies") or [])
                    ):
                        self._proven["off_earth_asset"] = ev

    def proven(self) -> dict[str, _Evidence]:
        with self._lock:
            return dict(self._proven)


def _flight_evidence(store: GroundStore) -> dict[str, _Evidence]:
    """First flight_logs row proving each flight-derived rung (earliest by tick)."""
    out: dict[str, _Evidence] = {}
    rows = store._fetchall(
        """
        SELECT flight_id, tick, outcome, achieved_apoapsis_m, achieved_periapsis_m, booster_recovered, payload_json
          FROM flight_logs ORDER BY tick ASC
        """
    )
    for row in rows:
        ev = _Evidence(int(row["tick"]), "", f"flight {row['flight_id']}")
        apo, peri = _num(row["achieved_apoapsis_m"]), _num(row["achieved_periapsis_m"])
        out.setdefault("first_launch", ev)
        if apo is not None and apo > KARMAN_LINE_M:
            out.setdefault("space_reached", ev)
        verdict = str(row["outcome"] or "").strip().lower()
        if verdict:
            if verdict in ORBIT_SUCCESS_OUTCOMES:
                out.setdefault("earth_orbit", ev)
        elif peri is not None and peri >= STABLE_EARTH_PERIAPSIS_M:
            out.setdefault("earth_orbit", ev)
        if row["booster_recovered"]:
            out.setdefault("booster_recovered", ev)
    return out


def _tick_time(store: GroundStore, tick: int) -> str:
    row = store._fetchone(
        "SELECT received_at FROM stream_packets WHERE tick >= ? ORDER BY tick ASC, seq ASC LIMIT 1", (tick,)
    )
    return row["received_at"] if row else ""


def _milestones(store: GroundStore, tracker: StatusTracker, first_packet_at: str | None, first_tick: int | None) -> list[dict[str, Any]]:
    tracker.scan_telemetry(store)
    proven = {**tracker.proven(), **_flight_evidence(store)}
    if first_packet_at is not None:
        proven["telemetry_live"] = _Evidence(first_tick or 0, first_packet_at, "first stream packet")
    ladder = []
    for key, label in LADDER:
        ev = proven.get(key)
        ladder.append(
            {
                "key": key,
                "label": label,
                "done": ev is not None,
                "tick": ev.tick if ev else None,
                "at": (ev.at or _tick_time(store, ev.tick)) if ev else None,
                "evidence": ev.source if ev else None,
            }
        )
    return ladder


# ----------------------------------------------------------------------
# Snapshot
# ----------------------------------------------------------------------


# Leaderboard score fields that make up booked assets (their names map to the NEV terms).
BOARD_ASSET_KEYS = ("infrastructure_value", "fleet_value", "earth_pads_and_boosters_value", "inventory_value",
                    "depot_inventory_value")


def _economy(store: GroundStore, telem: dict[str, Any], board_us: dict[str, Any] | None = None,
             board_tick: Any = None) -> dict[str, Any]:
    whoami = (store.get_cache("whoami") or {}).get("data") or {}
    cash = _num(telem.get("cash"))
    debt = _num(telem.get("credit_debt"))
    # NEV is only ever the server's own number; we never synthesize it from partial inputs.
    nev = _num(telem.get("net_economic_value"))
    nev_source = "telemetry_pulse" if nev is not None else None
    assets = None
    if board_us:
        # The public leaderboard row is the server's live NEV for us; whoami below is only the match start.
        if nev is None:
            nev = _num(board_us.get("net_economic_value"))
            nev_source = f"leaderboard, tick {board_tick}" if nev is not None else None
        parts = [_num(board_us.get(k)) for k in BOARD_ASSET_KEYS]
        assets = sum(v for v in parts if v is not None) if any(v is not None for v in parts) else None
    if nev is None:
        nev = _num(whoami.get("net_economic_value"))
        nev_source = "whoami (start of match)" if nev is not None else None
    return {
        "nev_usd": nev,
        "nev_source": nev_source,
        "cash_usd": cash,
        "credit_debt_usd": debt,
        "cash_minus_debt_usd": cash - debt if cash is not None and debt is not None else None,
        "assets_usd": assets,  # None unless the leaderboard row supplies the booked asset values
        "revenue_usd": {
            "beamed_power": _num(telem.get("beamed_power_revenue_usd")),
            "orbital_compute": _num(telem.get("orbital_compute_revenue_usd")),
        },
    }


def _credits(store: GroundStore) -> dict[str, Any]:
    """Anthropic team credits, from kv_cache['llm_budget'] = {"budget_usd": .., "spent_usd": ..}."""
    entry = store.get_cache("llm_budget")
    data = entry["data"] if entry else {}
    budget, spent = _num(data.get("budget_usd")), _num(data.get("spent_usd"))
    return {
        "budget_usd": budget,
        "spent_usd": spent,
        "left_usd": budget - spent if budget is not None and spent is not None else None,
    }


HISTORY_PULSES = 90
LINK_FRESH_SECONDS = 15


def _history(store: GroundStore) -> list[dict[str, Any]]:
    """Recent telemetry pulses (oldest first): tick, cash, weather clearance. Feeds the sparkline + weather strip."""
    rows = store._fetchall(
        "SELECT tick, payload_json, received_at FROM stream_packets WHERE kind = 'telemetry_pulse' "
        "ORDER BY stream_epoch DESC, seq DESC LIMIT ?",
        (HISTORY_PULSES,),
    )
    out = []
    for row in reversed(rows):
        try:
            data = json.loads(row["payload_json"])
        except ValueError:
            continue
        out.append(
            {
                "tick": int(row["tick"]),
                "at": row["received_at"],
                "cash": _num(data.get("cash")),
                "wx": redact((data.get("home_weather") or {}).get("clearance"), 16) or None,
            }
        )
    return out


def _seconds_per_tick(history: list[dict[str, Any]]) -> float | None:
    if len(history) < 2:
        return None
    t0, t1 = _parse_ts(history[0]["at"]), _parse_ts(history[-1]["at"])
    ticks = history[-1]["tick"] - history[0]["tick"]
    if not t0 or not t1 or ticks <= 0:
        return None
    return round((t1 - t0).total_seconds() / ticks, 2)


def build_snapshot(
    store: GroundStore,
    tracker: StatusTracker,
    ingestor_state: Any,
    control_state: Any,
    now: datetime | None = None,
    board_us: dict[str, Any] | None = None,
    board_tick: Any = None,
) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    cursor = store.get_cursor()
    telem = (store.get_cache("latest_telemetry") or {}).get("data") or {}
    span = store._fetchone(
        "SELECT MIN(received_at) AS first_at, MAX(received_at) AS last_at, MIN(tick) AS first_tick, "
        "MAX(tick) AS last_tick, COUNT(DISTINCT tick) AS ticks FROM stream_packets"
    ) or {}
    first_at, last_at = span.get("first_at"), span.get("last_at")
    first_dt = _parse_ts(first_at)
    last_dt = _parse_ts(last_at)

    packet_counts = store.get_packet_counts()
    flights = store.query_flights(limit=8)
    receipts = store.query_receipts(limit=8)
    directives = store.list_directives(limit=8)
    directive_counts = store.get_directive_counts()
    receipt_totals = store._fetchone(
        "SELECT COUNT(*) AS total, COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS failed FROM action_receipts"
    ) or {}
    recovered_total = store._fetchone(
        "SELECT COUNT(*) AS n FROM flight_logs WHERE booster_recovered = 1"
    ) or {}

    assemblies = []
    for a in telem.get("assemblies") or []:
        assemblies.append(
            {
                "id": redact(a.get("assembly_id"), 48),
                "label": redact(a.get("label"), 48),
                "node": redact(a.get("node_id"), 48),
                "in_transit": bool(a.get("in_transit")),
                "link_tier": redact(a.get("link_tier"), 32),
                "health_pct": None if _num(a.get("health")) is None else round(_num(a.get("health")) * 100),
                "fuel_t": _num(a.get("fuel_t")),
                "battery_kwh": _num(a.get("battery_kwh")),
                "bus_temp_k": _num(a.get("bus_temp_k")),
                "power_ratio": _num(a.get("power_ratio")),
                "has_fault": bool(a.get("has_fault")),
            }
        )

    weather = telem.get("home_weather") or {}
    seconds_since = (now - last_dt).total_seconds() if last_dt else None
    ledger_age = (now - first_dt).total_seconds() if first_dt else None
    history = _history(store)
    whoami = (store.get_cache("whoami") or {}).get("data") or {}
    port = whoami.get("home_spaceport") or {}

    return {
        "generated_at": now.isoformat(),
        "tick": cursor["last_tick"],
        "economy": _economy(store, telem, board_us, board_tick),
        "milestones": _milestones(store, tracker, first_at, span.get("first_tick")),
        "ops": {
            "assemblies": assemblies,
            "in_transit_count": telem.get("in_transit_count"),
            "command_queue_len": telem.get("command_queue_len"),
            "home_spaceport": redact(cursor["home_spaceport_id"] or telem.get("home_spaceport_id"), 48),
            "home_weather": redact(weather.get("clearance"), 16) or None,
            "weather": {
                "clearance": redact(weather.get("clearance"), 16) or None,
                "cloud_cover": _num(weather.get("cloud_cover")),
                "lightning_risk": _num(weather.get("lightning_risk")),
                "wind_shear_ms": _num(weather.get("wind_shear_ms")),
                "next_clear_eta_ticks": _num(weather.get("next_clear_eta_ticks")),
                "base_clear_prob": _num(port.get("base_clear_weather_prob")),
            },
            "spaceport": {
                "name": redact(port.get("name"), 48) or None,
                "region": redact(port.get("region"), 48) or None,
                "lat_deg": _num(port.get("lat_deg")),
                "lon_deg": _num(port.get("lon_deg")),
            },
            "recent_flights": [
                {
                    "tick": f["tick"],
                    "assembly": redact(f["assembly_id"], 48),
                    "outcome": redact(f["outcome"], 24),
                    "booster_recovered": bool(f["booster_recovered"]),
                }
                for f in flights
            ],
        },
        "swarm": {
            "directive_counts": directive_counts,
            "decisions": [
                {
                    "at": d["created_at"],
                    "mission": redact(d["mission_id"], 48),
                    "step": redact(d["step_name"], 48),
                    "status": redact(d["status"], 16),
                    "error": redact(d["last_error"], 100),
                }
                for d in directives
            ],
            "receipts_total": int(receipt_totals.get("total") or 0),
            "receipts_failed": int(receipt_totals.get("failed") or 0),
            "recent_receipts": [
                {"tick": r["tick"], "ok": bool(r["ok"]), "summary": redact(r["summary"], 90)} for r in receipts
            ],
            "recoveries": {
                "boosters_recovered": int(recovered_total.get("n") or 0),
                "stream_gap_recoveries": int(cursor["eviction_gaps"]),
                "ws_reconnects": int(getattr(ingestor_state, "reconnect_count", 0)),
            },
        },
        "health": {
            "ws_connected": bool(getattr(ingestor_state, "ws_connected", False)),
            "mode": redact(getattr(ingestor_state, "mode", ""), 24),
            "seconds_since_last_packet": None if seconds_since is None else round(seconds_since, 1),
            "ledger_age_seconds": None if ledger_age is None else round(ledger_age),
            "process_uptime_seconds": round(time.monotonic() - tracker.started_monotonic),
            "ticks_recorded": int(span.get("ticks") or 0),
            "packets_recorded": sum(packet_counts.values()),
            "control_loop_active": bool(getattr(control_state, "active", False)),
            "storage_backend": store.backend_name,
            # The recorder may run in another process, so the ledger's freshness is the link signal.
            "link_live": seconds_since is not None and seconds_since < LINK_FRESH_SECONDS,
            "seconds_per_tick": _seconds_per_tick(history),
            "packet_counts": packet_counts,
        },
        "credits": _credits(store),
        "company": {"name": redact(whoami.get("name"), 48) or None, "id": redact(cursor["company_id"] or whoami.get("company_id"), 32) or None},
        "history": history,
    }


# ----------------------------------------------------------------------
# HTML (server-rendered, no JS, meta-refresh) -- sized for reading at 3 feet
# ----------------------------------------------------------------------

REFRESH_SECONDS = 5


def _usd(v: float | None) -> str:
    if v is None:
        return "n/a"
    sign = "-" if v < 0 else ""
    v = abs(v)
    if v >= 1_000_000:
        return f"{sign}${v / 1_000_000:,.2f}M"
    if v >= 1_000:
        return f"{sign}${v / 1_000:,.1f}k"
    return f"{sign}${v:,.0f}"


def _dur(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m:02d}m" if h else f"{m}m {s:02d}s"


def _hhmmss(ts: str | None) -> str:
    dt = _parse_ts(ts)
    return dt.strftime("%H:%M:%S UTC") if dt else "n/a"


def _hhmm(ts: str | None) -> str:
    dt = _parse_ts(ts)
    return dt.strftime("%H:%M UTC") if dt else "n/a"


def _e(v: Any) -> str:
    return html.escape("n/a" if v is None or v == "" else str(v))


def _ago(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    return f"{seconds:.1f}s ago" if seconds < 60 else f"{_dur(seconds)} ago"


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v * 100:.0f}%"


def _bar(frac: float | None, cls: str = "") -> str:
    width = 0.0 if frac is None else max(0.0, min(1.0, frac)) * 100
    return f'<div class="bar {cls}"><i style="width:{width:.0f}%"></i></div>'


def _risk_cls(frac: float | None) -> str:
    if frac is None:
        return ""
    return "bad" if frac >= 0.6 else "warn" if frac >= 0.3 else "ok"


WX_CLASS = {"clear": "ok", "caution": "warn", "scrub": "bad"}


def _sparkline(values: list[float | None], w: int = 400, h: int = 60) -> str:
    pts = [v for v in values if v is not None]
    if len(pts) < 2:
        return ""
    lo, hi = min(pts), max(pts)
    step = w / (len(pts) - 1)

    def y(v: float) -> float:
        return h / 2 if hi == lo else h - 4 - (v - lo) / (hi - lo) * (h - 8)

    coords = " ".join(f"{i * step:.1f},{y(v):.1f}" for i, v in enumerate(pts))
    return (
        f'<svg class="spark" viewBox="0 0 {w} {h}" preserveAspectRatio="none" aria-hidden="true">'
        f'<polyline points="{coords}" fill="none" stroke="currentColor" stroke-width="3" '
        f'vector-effect="non-scaling-stroke" stroke-linejoin="round"/></svg>'
    )


FLOOR_CSS = """\
:root{--bg:#05070c;--fg:#eef3fa;--dim:#8494ab;--ok:#3ee087;--bad:#ff5d5d;--warn:#ffc53d;--card:#0e1522;--line:#1c2840;--accent:#6aa8ff}
*{box-sizing:border-box}
body{margin:0;color:var(--fg);font:19px/1.35 -apple-system,"SF Pro Text","Segoe UI",Roboto,sans-serif;padding:20px 28px;
  background:radial-gradient(1200px 500px at 85% -10%,#12234a55,transparent),radial-gradient(900px 400px at -10% 110%,#0d3a2a40,transparent),var(--bg);min-height:100vh}
header{display:flex;justify-content:space-between;align-items:center;margin-bottom:18px;gap:16px}
h1{font-size:32px;margin:0;letter-spacing:.06em} h1 small{color:var(--accent);font-weight:600}
.where{color:var(--dim);font-size:18px;margin-top:2px}
.pills{display:flex;gap:10px;align-items:center}
.pill{font-size:22px;font-weight:800;padding:6px 18px;border-radius:999px;letter-spacing:.06em;white-space:nowrap}
.pill.ok{background:var(--ok);color:#03130a} .pill.bad{background:var(--bad);color:#1a0303}
.pill.warn{background:var(--warn);color:#1a1203} .pill.dim{border:2px solid var(--line);color:var(--dim)}
.pill.ok::before{content:"";display:inline-block;width:12px;height:12px;border-radius:50%;background:#03130a;margin-right:10px;animation:pulse 1.4s infinite}
@keyframes pulse{50%{opacity:.25}}
.tiles{display:grid;grid-template-columns:1.25fr 1.25fr 1fr 1fr;gap:14px;margin-bottom:16px}
.tile,section{background:linear-gradient(180deg,#111a2a,var(--card));border:1px solid var(--line);border-radius:16px}
.tile{padding:14px 18px;position:relative;overflow:hidden}
.k,h2{color:var(--dim);font-size:15px;letter-spacing:.16em;font-weight:700;margin:0}
.tile .v{font-size:56px;font-weight:800;font-variant-numeric:tabular-nums;line-height:1.1;margin:4px 0}
.tile.hero .v{color:var(--ok);font-size:64px}
.s{color:var(--dim);font-size:16px}
.spark{position:absolute;right:14px;top:14px;width:46%;height:56px;color:var(--accent);opacity:.9}
.grid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:16px;align-items:start}
section{padding:14px 18px;margin-bottom:16px} h2{margin-bottom:10px}
ul{list-style:none;margin:0;padding:0} li{padding:3px 0}
.progress{display:flex;align-items:center;gap:12px;margin-bottom:10px} .progress .bar{flex:1;height:12px}
.progress b{font-size:22px}
.ladder li{display:flex;gap:10px;align-items:baseline;font-size:22px;padding:5px 0;border-top:1px solid var(--line)}
.ladder li:first-child{border-top:0}
.ladder .box{width:26px;font-weight:800} .ladder .lbl{flex:1} .ladder .ts{font-size:15px;color:var(--dim);text-align:right}
.ladder .done .box{color:var(--ok)} .ladder .todo{color:var(--dim)}
.bar{height:10px;background:#1a2438;border-radius:99px;overflow:hidden} .bar i{display:block;height:100%;background:var(--accent);border-radius:99px}
.bar.ok i{background:var(--ok)} .bar.warn i{background:var(--warn)} .bar.bad i{background:var(--bad)}
.m{display:grid;grid-template-columns:130px 1fr 80px;gap:12px;align-items:center;margin:7px 0} .m span{color:var(--dim);font-size:16px} .m b{text-align:right;font-variant-numeric:tabular-nums}
.wxtop{display:flex;gap:16px;align-items:center;margin-bottom:8px}
.wxbadge{font-size:30px;font-weight:900;letter-spacing:.08em;padding:4px 18px;border-radius:12px}
.wxbadge.ok{background:#3ee08722;color:var(--ok)} .wxbadge.warn{background:#ffc53d22;color:var(--warn)} .wxbadge.bad{background:#ff5d5d22;color:var(--bad)} .wxbadge.dim{color:var(--dim);border:1px solid var(--line)}
.wxeta{font-size:20px}
.strip{display:flex;gap:2px;height:22px;margin:10px 0 4px} .strip i{flex:1;background:#1a2438;border-radius:2px}
.strip i.ok{background:var(--ok)} .strip i.warn{background:var(--warn)} .strip i.bad{background:var(--bad)}
.okc{color:var(--ok)} .warnc{color:var(--warn)} .badc{color:var(--bad)} .dimc{color:var(--dim)}
.asm{padding:8px 0;border-top:1px solid var(--line)} .asm:first-of-type{border-top:0}
.asmh{display:flex;gap:8px;align-items:center;flex-wrap:wrap;font-size:21px}
.tag{font-size:14px;color:var(--dim);border:1px solid var(--line);border-radius:6px;padding:1px 8px} .tag.bad{color:var(--bad);border-color:var(--bad)}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:10px;text-align:center}
.stats div{background:#0a101b;border-radius:10px;padding:8px 4px} .stats b{display:block;font-size:28px}
.failed{color:var(--bad)} .pending{color:var(--warn)} .submitted{color:var(--ok)}
footer{color:var(--dim);font-size:15px;display:flex;justify-content:space-between;gap:16px;flex-wrap:wrap;border-top:1px solid var(--line);padding-top:10px}
@media (max-width:1100px){.tiles,.grid{grid-template-columns:1fr 1fr}}
@media (max-width:700px){.tiles,.grid{grid-template-columns:1fr} .spark{display:none}}
.pill.toggle{text-decoration:none;font-size:16px;font-weight:600;padding:6px 14px}
.launches{margin-bottom:18px} .ltable{width:100%;border-collapse:collapse;font-size:22px}
.ltable th{color:var(--dim);font-size:15px;letter-spacing:.12em;text-align:left;font-weight:700;padding:2px 10px 6px 0;text-transform:uppercase}
.ltable td{padding:6px 10px 6px 0;border-top:1px solid #1f2a3d;white-space:nowrap} .ltable .ln{text-align:right;font-variant-numeric:tabular-nums}
.lkind{font-size:15px;font-weight:800;letter-spacing:.08em;color:var(--dim);border:1px solid #2a3854;border-radius:6px;padding:2px 8px}
.lkind.live{color:#03130a;background:var(--ok);border-color:var(--ok)}
.lbadge{font-weight:900;letter-spacing:.06em;padding:2px 12px;border-radius:8px;font-size:20px}
.lbadge.ok{background:#39e07a26;color:var(--ok)} .lbadge.bad{background:#ff5a5a26;color:var(--bad)}
.lsub{color:var(--dim);font-size:18px}
.recent .evl li{display:flex;gap:10px;font-size:18px;line-height:1.3;padding:5px 0;border-top:1px solid #1f2a3d}
.recent .evl li:first-child{border-top:0} .recent .et{color:var(--dim);font-size:15px;min-width:52px;padding-top:2px}
.recent .evl li.ok .em{color:var(--ok)} .recent .evl li.warn .em{color:var(--warn)} .recent .evl li.bad .em{color:var(--bad)}
.recent h2 a{color:var(--dim)}
"""

COMPACT_CSS = """\
:root{--bg:#0a0c10;--fg:#e6e9ef;--muted:#8b93a3;--faint:#5b6372;--ok:#4ade80;--bad:#f87171;--warn:#fbbf24;
  --card:#11141a;--line:rgba(255,255,255,.06);--track:rgba(255,255,255,.07);--accent:#7aa2f7}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Roboto,sans-serif;
  -webkit-font-smoothing:antialiased;font-feature-settings:"tnum"}
.wrap{max-width:1360px;margin:0 auto;padding:40px 48px 32px}
header{display:flex;justify-content:space-between;align-items:flex-end;margin-bottom:36px;gap:24px}
h1{font-size:20px;font-weight:600;margin:0;letter-spacing:-.01em}
h1 small{font-size:13px;font-weight:500;color:var(--faint);margin-left:10px}
.where{color:var(--muted);font-size:13px;margin-top:6px}
.pills{display:flex;gap:8px}
.pill{font-size:11px;font-weight:600;letter-spacing:.08em;padding:5px 11px;border-radius:999px;border:1px solid var(--line);color:var(--muted);display:flex;align-items:center;gap:7px}
.pill::before{content:"";width:6px;height:6px;border-radius:50%;background:var(--faint)}
.pill.ok{color:var(--ok);border-color:rgba(74,222,128,.25);background:rgba(74,222,128,.06)} .pill.ok::before{background:var(--ok);box-shadow:0 0 0 3px rgba(74,222,128,.18);animation:pulse 2s infinite}
.pill.bad{color:var(--bad);border-color:rgba(248,113,113,.3);background:rgba(248,113,113,.06)} .pill.bad::before{background:var(--bad)}
.pill.warn{color:var(--warn);border-color:rgba(251,191,36,.3)} .pill.warn::before{background:var(--warn)}
@keyframes pulse{50%{opacity:.35}}
.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:20px;margin-bottom:20px}
.tile,section{background:var(--card);border:1px solid var(--line);border-radius:12px}
.tile{padding:22px 24px}
.k{color:var(--muted);font-size:12px;font-weight:500}
.tile .v{font-size:30px;font-weight:600;letter-spacing:-.02em;margin:10px 0 6px;line-height:1.1}
.tile.hero .v{color:var(--ok)}
.s{color:var(--faint);font-size:12px}
.spark{display:block;width:100%;height:28px;margin-top:14px;color:var(--accent);opacity:.8}
.grid{display:grid;grid-template-columns:1fr 1fr 1fr;gap:20px;align-items:start}
.col{display:flex;flex-direction:column;gap:20px}
section{padding:22px 24px}
h2{display:flex;justify-content:space-between;align-items:baseline;margin:0 0 18px;font-size:13px;font-weight:600}
h2 span{font-size:12px;font-weight:400;color:var(--faint)}
ul{list-style:none;margin:0;padding:0} li{padding:4px 0}
.progress{display:flex;align-items:center;gap:12px;margin-bottom:14px} .progress .bar{flex:1}
.progress b{font-size:12px;font-weight:500;color:var(--muted)}
.ladder li{display:flex;gap:12px;align-items:center;padding:9px 0;border-top:1px solid var(--line)}
.ladder li:first-child{border-top:0}
.ladder .box{width:16px;height:16px;border-radius:50%;border:1.5px solid var(--faint);font-size:0;flex:none}
.ladder .done .box{border-color:var(--ok);background:var(--ok);box-shadow:inset 0 0 0 3px var(--card)}
.ladder .lbl{flex:1} .ladder .todo .lbl{color:var(--muted)}
.ladder .ts{font-size:12px;color:var(--faint)}
.bar{height:4px;background:var(--track);border-radius:99px;overflow:hidden} .bar i{display:block;height:100%;background:var(--accent);border-radius:99px}
.bar.ok i{background:var(--ok)} .bar.warn i{background:var(--warn)} .bar.bad i{background:var(--bad)}
.m{display:grid;grid-template-columns:96px 1fr 52px;gap:14px;align-items:center;margin:10px 0}
.m span{color:var(--muted);font-size:13px} .m b{text-align:right;font-weight:500;font-size:13px}
.wxtop{display:flex;gap:14px;align-items:center;margin-bottom:18px}
.wxbadge{font-size:11px;font-weight:600;letter-spacing:.1em;padding:5px 10px;border-radius:6px}
.wxbadge.ok{background:rgba(74,222,128,.1);color:var(--ok)} .wxbadge.warn{background:rgba(251,191,36,.1);color:var(--warn)}
.wxbadge.bad{background:rgba(248,113,113,.1);color:var(--bad)} .wxbadge.dim{color:var(--muted);border:1px solid var(--line)}
.wxeta{font-size:14px} .wxeta .s{margin-top:2px}
.strip{display:flex;gap:2px;height:14px;margin:20px 0 8px} .strip i{flex:1;background:var(--track);border-radius:1px;opacity:.85}
.strip i.ok{background:var(--ok);opacity:.55} .strip i.warn{background:var(--warn)} .strip i.bad{background:var(--bad)}
.legend{display:flex;justify-content:space-between;font-size:11px;color:var(--faint)}
.legend i{display:inline-block;width:8px;height:8px;border-radius:2px;margin:0 4px 0 10px;vertical-align:-1px}
.legend i.ok{background:var(--ok)} .legend i.warn{background:var(--warn)} .legend i.bad{background:var(--bad)}
.okc{color:var(--ok)} .warnc{color:var(--warn)} .badc{color:var(--bad)} .dimc{color:var(--faint)}
.asm+.asm{margin-top:16px;padding-top:16px;border-top:1px solid var(--line)}
.asmh{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:6px} .asmh b{font-weight:500;margin-right:4px}
.tag{font-size:11px;color:var(--muted);background:var(--track);border-radius:4px;padding:1px 7px} .tag.bad{color:var(--bad);background:rgba(248,113,113,.1)}
.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;text-align:center}
.stats div{background:rgba(255,255,255,.025);border-radius:8px;padding:10px 0} .stats b{display:block;font-size:20px;font-weight:600} .stats .s{color:var(--muted)}
.failed{color:var(--bad)} .pending{color:var(--warn)} .submitted{color:var(--ok)}
.sub{margin-top:16px;color:var(--faint);font-size:12px}
footer{color:var(--faint);font-size:12px;display:flex;justify-content:space-between;gap:16px;flex-wrap:wrap;margin-top:36px}
@media (max-width:1100px){.tiles,.grid{grid-template-columns:1fr 1fr}}
@media (max-width:700px){.wrap{padding:24px 20px} .tiles,.grid{grid-template-columns:1fr}}
.pill.toggle{text-decoration:none} .pill.toggle::before{display:none} .pill.toggle:hover{color:var(--fg)}
.launches{margin-bottom:20px} .ltable{width:100%;border-collapse:collapse;font-size:14px}
.ltable th{color:var(--faint);font-size:12px;font-weight:500;text-align:left;padding:0 12px 8px 0}
.ltable td{padding:9px 12px 9px 0;border-top:1px solid var(--line);white-space:nowrap} .ltable .ln{text-align:right}
.lkind{font-size:11px;font-weight:600;letter-spacing:.08em;color:var(--muted);background:var(--track);border-radius:4px;padding:2px 7px}
.lkind.live{color:var(--ok);background:rgba(74,222,128,.1)}
.lbadge{font-size:11px;font-weight:600;letter-spacing:.1em;padding:3px 9px;border-radius:6px}
.lbadge.ok{background:rgba(74,222,128,.1);color:var(--ok)} .lbadge.bad{background:rgba(248,113,113,.1);color:var(--bad)}
.ltable b{font-weight:500} .lsub{color:var(--faint);font-size:12px}
.recent .evl li{display:flex;gap:10px;font-size:13px;padding:6px 0;border-top:1px solid var(--line)}
.recent .evl li:first-child{border-top:0} .recent .et{color:var(--faint);font-size:12px;min-width:44px}
.recent .evl li.ok .em{color:var(--ok)} .recent .evl li.warn .em{color:var(--warn)} .recent .evl li.bad .em{color:var(--bad)}
.recent h2 a{color:var(--faint);text-decoration:none}
"""

VIEWS = ("floor", "compact")


def render_html(s: dict[str, Any], view: str = "floor") -> str:
    """``floor``: big type for the judging floor (default). ``compact``: calmer desk view."""
    compact = view == "compact"
    eco, ops, swarm, health, credits = s["economy"], s["ops"], s["swarm"], s["health"], s["credits"]
    history = s.get("history") or []
    company = s.get("company") or {}
    port = ops.get("spaceport") or {}
    wx = ops.get("weather") or {}
    stale = health["seconds_since_last_packet"]
    spt = health.get("seconds_per_tick")
    link_cls, link_txt = ("ok", "LIVE") if health.get("link_live") else ("bad", "NO LINK")
    loop_cls, loop_txt = ("warn", "AUTOPILOT ON") if health["control_loop_active"] else ("dim", "READ-ONLY")

    def tile(label: str, value: str, sub: str = "", cls: str = "", extra: str = "") -> str:
        return (
            f'<div class="tile {cls}"><div class="k">{_e(label)}</div>'
            f'<div class="v">{_e(value)}</div><div class="s">{_e(sub)}</div>{extra}</div>'
        )

    def lbl(text: str) -> str:
        return text if compact else text.upper()

    # --- headline tiles -------------------------------------------------
    nev_sub = eco["nev_source"] or (
        f"cash - debt = {_usd(eco['cash_minus_debt_usd'])}" if eco["cash_minus_debt_usd"] is not None else "awaiting server NEV"
    )
    cash_series = [h["cash"] for h in history]
    known_cash = [c for c in cash_series if c is not None]
    if len(known_cash) >= 2:
        delta = known_cash[-1] - known_cash[0]
        ticks = history[-1]["tick"] - history[0]["tick"]
        cash_sub = f"{'+' if delta >= 0 else ''}{_usd(delta)} over {'' if compact else 'last '}{ticks} ticks · debt {_usd(eco['credit_debt_usd'])}"
    else:
        cash_sub = f"debt {_usd(eco['credit_debt_usd'])}"
    rev = eco["revenue_usd"]
    rev_parts = [v for v in (rev["beamed_power"], rev["orbital_compute"]) if v is not None]
    rev_total = sum(rev_parts) if rev_parts else None
    tick_sub = f"{spt:.1f} s/tick · {health['ticks_recorded']:,} recorded" if spt else f"{health['ticks_recorded']:,} recorded"
    tiles = "".join(
        [
            tile(lbl("Net economic value"), _usd(eco["nev_usd"]), nev_sub, "hero"),
            tile(lbl("Cash"), _usd(eco["cash_usd"]), cash_sub, "cash", _sparkline(cash_series)),
            tile(lbl("Revenue"), _usd(rev_total), f"{'power' if compact else 'beamed power'} {_usd(rev['beamed_power'])} · compute {_usd(rev['orbital_compute'])}"),
            tile(lbl("Tick"), f"{s['tick']:,}", tick_sub),
        ]
    )

    # --- milestones -----------------------------------------------------
    done = sum(1 for m in s["milestones"] if m["done"])
    total = len(s["milestones"]) or 1

    def rung(m: dict[str, Any]) -> str:
        stamp = f"{_hhmmss(m['at'])} · tick {m['tick']}" if m["done"] else ""
        return (
            f'<li class="{"done" if m["done"] else "todo"}"><span class="box">{"&#10003;" if m["done"] else "&#9675;"}</span>'
            f'<span class="lbl">{_e(m["label"])}</span><span class="ts">{html.escape(stamp)}</span></li>'
        )

    rungs = "".join(rung(m) for m in s["milestones"])

    # --- weather --------------------------------------------------------
    clearance = (wx.get("clearance") or "").lower()
    eta = wx.get("next_clear_eta_ticks")
    if clearance == "clear":
        eta_txt = "launch window open"
    elif eta is not None:
        eta_txt = f"clears in ~{eta:.0f} ticks" + (f" (~{_dur(eta * spt)})" if spt else "")
    else:
        eta_txt = "no clearance forecast"
    strip = "".join(
        f'<i class="{WX_CLASS.get((h["wx"] or "").lower(), "")}" title="tick {h["tick"]}: {_e(h["wx"])}"></i>' for h in history
    )
    shear = wx.get("wind_shear_ms")
    legend = (
        f'<div class="legend"><span>last {len(history)} ticks</span><span><i class="ok"></i>clear <i class="warn"></i>caution <i class="bad"></i>scrub</span></div>'
        if compact
        else f'<div class="s">last {len(history)} ticks · <span class="okc">clear</span> · <span class="warnc">caution</span> · <span class="badc">scrub</span></div>'
    )
    weather = f"""
<section>{'<h2>Weather<span>home pad</span></h2>' if compact else '<h2>WEATHER · HOME PAD</h2>'}
<div class="wxtop"><div class="wxbadge {WX_CLASS.get(clearance, 'dim')}">{_e(clearance.upper() or None)}</div>
<div class="wxeta">{_e(eta_txt)}<div class="s">base clear-sky odds {_pct(wx.get('base_clear_prob'))}</div></div></div>
<div class="meters">
<div class="m"><span>cloud cover</span>{_bar(wx.get('cloud_cover'), _risk_cls(wx.get('cloud_cover')))}<b>{_pct(wx.get('cloud_cover'))}</b></div>
<div class="m"><span>lightning risk</span>{_bar(wx.get('lightning_risk'), _risk_cls(wx.get('lightning_risk')))}<b>{_pct(wx.get('lightning_risk'))}</b></div>
<div class="m"><span>wind shear</span>{_bar(None if shear is None else shear / 60, _risk_cls(None if shear is None else shear / 60))}<b>{_e(None if shear is None else f'{shear:.0f} m/s')}</b></div>
</div>
<div class="strip">{strip}</div>{legend}
</section>"""

    # --- fleet ----------------------------------------------------------
    def asm(a: dict[str, Any]) -> str:
        where = "IN TRANSIT" if a["in_transit"] else a["node"]
        temp = a.get("bus_temp_k")
        hp = a["health_pct"]
        bits = [
            f"battery {_e(a.get('battery_kwh'))} kWh",
            f"power {_pct(a.get('power_ratio'))}",
            f"bus {temp - 273.15:.0f}°C" if temp is not None else "bus n/a",
            f"fuel {_e(a['fuel_t'])} t",
        ]
        fault = '<span class="tag bad">FAULT</span>' if a.get("has_fault") else ""
        return (
            f'<div class="asm"><div class="asmh"><b>{_e(a["label"] or a["id"])}</b>{fault}'
            f'<span class="tag">{_e(where)}</span><span class="tag">{_e(a["link_tier"])}</span></div>'
            f'<div class="m"><span>health</span>{_bar(None if hp is None else hp / 100, "ok" if (hp or 0) >= 70 else "warn" if (hp or 0) >= 40 else "bad")}<b>{_e(hp)}%</b></div>'
            f'<div class="s">{" · ".join(bits)}</div></div>'
        )

    fleet = "".join(asm(a) for a in ops["assemblies"]) or '<div class="s">no assemblies reported</div>'

    launches_html = render_launches(s.get("launches"), compact, _usd, _hhmm)
    from .events import render_recent_strip  # local import: events imports status

    recent_html = render_recent_strip((s.get("recent_events") or [])[: 8 if compact else 6], compact)

    dc = swarm["directive_counts"]
    decisions = "".join(
        f'<li class="{_e(d["status"]).lower()}">{_e(_hhmmss(d["at"]))} · {_e(d["mission"])} / {_e(d["step"])} · <b>{_e(d["status"])}</b></li>'
        for d in swarm["decisions"][:5]
    ) or '<li class="dimc">no decisions yet</li>'
    rec = swarm["recoveries"]
    ok_receipts = swarm["receipts_total"] - swarm["receipts_failed"]

    where = " · ".join(x for x in (port.get("name"), port.get("region")) if x) or ops["home_spaceport"]
    coords = (
        f" ({port['lat_deg']:.2f}°, {port['lon_deg']:.2f}°)" if port.get("lat_deg") is not None and port.get("lon_deg") is not None else ""
    )
    kinds = " · ".join(f"{k} {v:,}" for k, v in sorted((health.get("packet_counts") or {}).items())) or "no packets"
    toggle = '<a class="pill dim toggle" href="/ranks">Ranks</a>' + (
        '<a class="pill dim toggle" href="?view=floor">Floor view</a>'
        if compact
        else '<a class="pill dim toggle" href="?view=compact">Compact view</a>'
    )
    credits_txt = (
        f"Claude credits {_usd(credits['left_usd'])} left of {_usd(credits['budget_usd'])}"
        if credits["left_usd"] is not None
        else "Claude credits n/a"
    )

    body = (
        f"""<div class="wrap">
<header><div><h1>ButtonsMissing Mission Control<small>{_e(company.get('id'))}</small></h1>
<div class="where">{_e(where)}{_e(coords) if coords else ''}</div></div>
<div class="pills">{toggle}<div class="pill {loop_cls}">{loop_txt}</div><div class="pill {link_cls}">{link_txt}</div></div></header>
<div class="tiles">{tiles}</div>
{launches_html}
<div class="grid">
<div class="col">
<section><h2>Milestones<span>proven by telemetry</span></h2>
<div class="progress">{_bar(done / total, 'ok')}<b>{done} of {len(s['milestones'])}</b></div>
<ul class="ladder">{rungs}</ul></section>
</div>
<div class="col">{weather}
<section><h2>Fleet<span>{len(ops['assemblies'])} active · {_e(ops['in_transit_count'] or 0)} in transit · queue {_e(ops['command_queue_len'] or 0)}</span></h2>{fleet}</section>
</div>
<div class="col">
<section><h2>Swarm<span>receipts {_e(ok_receipts)}/{_e(swarm['receipts_total'])} ok</span></h2>
<div class="stats"><div><b class="okc">{_e(dc.get('SUBMITTED', 0))}</b><span class="s">sent</span></div>
<div><b class="warnc">{_e(dc.get('PENDING', 0))}</b><span class="s">pending</span></div>
<div><b class="badc">{_e(dc.get('FAILED', 0))}</b><span class="s">failed</span></div></div>
<ul class="sub">{decisions}</ul></section>
{recent_html}
</div></div>
<footer><span>Last packet {_e(_ago(stale))} · {health['packets_recorded']:,} packets over {_e(_dur(health['ledger_age_seconds']))} · {_e(rec['stream_gap_recoveries'])} gaps · {_e(rec['ws_reconnects'])} reconnects · {_e(credits_txt)}</span>
<span>Read-only · {_e(health['storage_backend'])} · refreshes every {REFRESH_SECONDS}s · {_e(_hhmmss(s['generated_at']))}</span></footer>
</div>"""
        if compact
        else f"""
<header><div><h1>BUTTONSMISSING · MISSION CONTROL <small>{_e(company.get('id'))}</small></h1>
<div class="where">{_e(where)}{_e(coords) if coords else ''}</div></div>
<div class="pills">{toggle}<div class="pill {loop_cls}">{loop_txt}</div><div class="pill {link_cls}">{link_txt}</div></div></header>
<div class="tiles">{tiles}</div>
{launches_html}
<div class="grid">
<div>
<section><h2>MILESTONES · PROVEN BY TELEMETRY</h2>
<div class="progress">{_bar(done / total, 'ok')}<b>{done}/{len(s['milestones'])}</b></div>
<ul class="ladder">{rungs}</ul></section>
</div>
<div>{weather}
<section><h2>FLEET · {len(ops['assemblies'])} ASSEMBL{'Y' if len(ops['assemblies']) == 1 else 'IES'} · {_e(ops['in_transit_count'] or 0)} IN TRANSIT · QUEUE {_e(ops['command_queue_len'] or 0)}</h2>{fleet}</section>
</div>
<div>
<section><h2>SWARM</h2>
<div class="stats"><div><b class="okc">{_e(dc.get('SUBMITTED', 0))}</b><span class="s">sent</span></div>
<div><b class="warnc">{_e(dc.get('PENDING', 0))}</b><span class="s">pending</span></div>
<div><b class="badc">{_e(dc.get('FAILED', 0))}</b><span class="s">failed</span></div></div>
<ul style="margin-top:10px">{decisions}</ul>
<div class="s" style="margin-top:8px">receipts {_e(ok_receipts)}/{_e(swarm['receipts_total'])} ok · {_e(rec['boosters_recovered'])} boosters recovered · {_e(rec['stream_gap_recoveries'])} stream gaps · {_e(rec['ws_reconnects'])} reconnects</div></section>
{recent_html}
<section><h2>RECORDER</h2>
<div class="m"><span>last packet</span><div></div><b>{_e(_ago(stale))}</b></div>
<div class="m"><span>ledger age</span><div></div><b>{_e(_dur(health['ledger_age_seconds']))}</b></div>
<div class="m"><span>packets</span><div></div><b>{health['packets_recorded']:,}</b></div>
<div class="s">{_e(kinds)}</div></section>
</div></div>
<footer><span>read-only view of the ledger ({_e(health['storage_backend'])}) · refreshes every {REFRESH_SECONDS}s · {_e(credits_txt)}</span>
<span>generated {_e(_hhmmss(s['generated_at']))} · page process up {_e(_dur(health['process_uptime_seconds']))}</span></footer>
"""
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="{REFRESH_SECONDS}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_e(s['tick'])} · ButtonsMissing Mission Control</title>
<style>
{COMPACT_CSS if compact else FLOOR_CSS}</style></head><body>{body}</body></html>"""
