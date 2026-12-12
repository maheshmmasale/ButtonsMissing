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


def _economy(store: GroundStore, telem: dict[str, Any]) -> dict[str, Any]:
    whoami = (store.get_cache("whoami") or {}).get("data") or {}
    cash = _num(telem.get("cash"))
    debt = _num(telem.get("credit_debt"))
    # NEV is only ever the server's own number; we never synthesize it from partial inputs.
    nev = _num(telem.get("net_economic_value"))
    nev_source = "telemetry_pulse" if nev is not None else None
    if nev is None:
        nev = _num(whoami.get("net_economic_value"))
        nev_source = "whoami (start of match)" if nev is not None else None
    return {
        "nev_usd": nev,
        "nev_source": nev_source,
        "cash_usd": cash,
        "credit_debt_usd": debt,
        "cash_minus_debt_usd": cash - debt if cash is not None and debt is not None else None,
        "assets_usd": None,  # appraisal model lands with the economy module (#8)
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


def build_snapshot(
    store: GroundStore,
    tracker: StatusTracker,
    ingestor_state: Any,
    control_state: Any,
    now: datetime | None = None,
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
            }
        )

    weather = telem.get("home_weather") or {}
    seconds_since = (now - last_dt).total_seconds() if last_dt else None
    ledger_age = (now - first_dt).total_seconds() if first_dt else None

    return {
        "generated_at": now.isoformat(),
        "tick": cursor["last_tick"],
        "economy": _economy(store, telem),
        "milestones": _milestones(store, tracker, first_at, span.get("first_tick")),
        "ops": {
            "assemblies": assemblies,
            "in_transit_count": telem.get("in_transit_count"),
            "command_queue_len": telem.get("command_queue_len"),
            "home_spaceport": redact(cursor["home_spaceport_id"] or telem.get("home_spaceport_id"), 48),
            "home_weather": redact(weather.get("clearance"), 16) or None,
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
        },
        "credits": _credits(store),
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


def _e(v: Any) -> str:
    return html.escape("n/a" if v is None or v == "" else str(v))


def render_html(s: dict[str, Any]) -> str:
    eco, ops, swarm, health, credits = s["economy"], s["ops"], s["swarm"], s["health"], s["credits"]
    stale = health["seconds_since_last_packet"]
    link_ok = health["ws_connected"] and stale is not None and stale < 15
    link_cls, link_txt = ("ok", "LIVE") if link_ok else ("bad", "NO LINK")

    def tile(label: str, value: str, sub: str = "", cls: str = "") -> str:
        return (
            f'<div class="tile {cls}"><div class="k">{_e(label)}</div>'
            f'<div class="v">{_e(value)}</div><div class="s">{_e(sub)}</div></div>'
        )

    nev_sub = eco["nev_source"] or (
        f"cash - debt = {_usd(eco['cash_minus_debt_usd'])}" if eco["cash_minus_debt_usd"] is not None else "awaiting server NEV"
    )
    tiles = "".join(
        [
            tile("NEV", _usd(eco["nev_usd"]), nev_sub, "hero"),
            tile("CASH", _usd(eco["cash_usd"]), f"debt {_usd(eco['credit_debt_usd'])}"),
            tile("ASSETS", _usd(eco["assets_usd"]), "appraisal pending (#8)"),
            tile("TICK", f"{s['tick']:,}", f"{health['ticks_recorded']:,} recorded"),
            tile("UPTIME", _dur(health["ledger_age_seconds"]), f"process {_dur(health['process_uptime_seconds'])}"),
            tile("CREDITS LEFT", _usd(credits["left_usd"]), f"of {_usd(credits['budget_usd'])}"),
        ]
    )

    def rung(m: dict[str, Any]) -> str:
        stamp = f"{_hhmmss(m['at'])} · tick {m['tick']}" if m["done"] else ""
        return (
            f'<li class="{"done" if m["done"] else "todo"}"><span class="box">{"&#10003;" if m["done"] else "&#9675;"}</span>'
            f'<span class="lbl">{_e(m["label"])}</span><span class="ts">{html.escape(stamp)}</span></li>'
        )

    rungs = "".join(rung(m) for m in s["milestones"])

    asm_rows = "".join(
        f"<tr><td>{_e(a['label'] or a['id'])}</td><td>{_e('IN TRANSIT' if a['in_transit'] else a['node'])}</td>"
        f"<td>{_e(a['link_tier'])}</td><td>{_e(a['health_pct'])}%</td><td>{_e(a['fuel_t'])} t</td></tr>"
        for a in ops["assemblies"]
    ) or '<tr><td colspan="5">no assemblies reported</td></tr>'

    flights = "".join(
        f"<li>t{f['tick']} · {_e(f['assembly'])} · <b>{_e(f['outcome'])}</b>{' · booster recovered' if f['booster_recovered'] else ''}</li>"
        for f in ops["recent_flights"][:4]
    ) or "<li>no flights yet</li>"

    dc = swarm["directive_counts"]
    decisions = "".join(
        f'<li class="{_e(d["status"]).lower()}">{_e(_hhmmss(d["at"]))} · {_e(d["mission"])} / {_e(d["step"])} · <b>{_e(d["status"])}</b></li>'
        for d in swarm["decisions"][:5]
    ) or "<li>no decisions yet</li>"
    rec = swarm["recoveries"]

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="{REFRESH_SECONDS}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ButtonsMissing · Mission Control</title>
<style>
:root{{--bg:#06080d;--fg:#f4f7fb;--dim:#8fa0b8;--ok:#39e07a;--bad:#ff5a5a;--warn:#ffc233;--card:#111827}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--fg);font:20px/1.3 -apple-system,Segoe UI,Roboto,sans-serif;padding:20px 28px}}
header{{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px}}
h1{{font-size:34px;margin:0;letter-spacing:.04em}}
.pill{{font-size:34px;font-weight:800;padding:2px 22px;border-radius:999px}}
.pill.ok{{background:var(--ok);color:#03130a}} .pill.bad{{background:var(--bad);color:#1a0303}}
.tiles{{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;margin-bottom:18px}}
.tile{{background:var(--card);border-radius:14px;padding:12px 18px}}
.tile .k{{color:var(--dim);font-size:20px;letter-spacing:.12em}}
.tile .v{{font-size:64px;font-weight:800;font-variant-numeric:tabular-nums}}
.tile.hero .v{{color:var(--ok);font-size:76px}}
.tile .s{{color:var(--dim);font-size:18px}}
.cols{{display:grid;grid-template-columns:1.1fr 1fr;gap:18px}}
section{{background:var(--card);border-radius:14px;padding:14px 18px;margin-bottom:18px}}
h2{{margin:0 0 8px;font-size:22px;color:var(--dim);letter-spacing:.12em}}
ul{{list-style:none;margin:0;padding:0}} li{{padding:3px 0}}
.ladder li{{display:flex;gap:12px;align-items:baseline;font-size:26px}}
.ladder .box{{width:34px;font-weight:800}} .ladder .lbl{{flex:1}} .ladder .ts{{font-size:18px;color:var(--dim)}}
.ladder .done .box{{color:var(--ok)}} .ladder .todo{{color:var(--dim)}}
table{{width:100%;border-collapse:collapse;font-size:20px}} td{{padding:4px 8px 4px 0;border-top:1px solid #1f2a3d}}
.failed{{color:var(--bad)}} .pending{{color:var(--warn)}} .submitted{{color:var(--ok)}}
footer{{color:var(--dim);font-size:16px}}
</style></head><body>
<header><h1>BUTTONSMISSING · MISSION CONTROL</h1>
<div class="pill {link_cls}">{link_txt}</div></header>
<div class="tiles">{tiles}</div>
<div class="cols">
<div>
<section><h2>MILESTONES · PROVEN BY TELEMETRY</h2><ul class="ladder">{rungs}</ul></section>
</div>
<div>
<section><h2>LIVE OPS · {_e(ops['home_spaceport'])} · weather {_e(ops['home_weather'])}</h2>
<table>{asm_rows}</table><ul style="margin-top:8px">{flights}</ul></section>
<section><h2>SWARM · {_e(dc.get('SUBMITTED', 0))} sent · {_e(dc.get('PENDING', 0))} pending · {_e(dc.get('FAILED', 0))} failed</h2>
<ul>{decisions}</ul>
<div class="s" style="color:var(--dim);margin-top:6px">recoveries: {_e(rec['boosters_recovered'])} boosters · {_e(rec['stream_gap_recoveries'])} stream gaps · {_e(rec['ws_reconnects'])} reconnects · receipts {_e(swarm['receipts_total'] - swarm['receipts_failed'])}/{_e(swarm['receipts_total'])} ok</div></section>
</div></div>
<footer>read-only view of the ledger · refreshes every {REFRESH_SECONDS}s · generated {_e(_hhmmss(s['generated_at']))} · last packet {_e(health['seconds_since_last_packet'])}s ago</footer>
</body></html>"""
