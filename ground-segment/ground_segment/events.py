"""Read-only event record (/events, /events.csv, and the "Recent events" strip on /status).

Sources, all read-only:
  * the ledger's stream_packets of kinds event, action_receipt, flight_playback,
    command_queued, order_fill, dm_received;
  * HITL flight-stand runs from launches.db (LaunchLog), placed on the tick the
    recorder was at when the result file was saved.
Every row is normalised to {tick, at, kind, severity, category, message, assembly}
and every server/peer string goes through status.redact (token scrubbing).
No game-API calls; the ledger is never written.
"""

from __future__ import annotations

import csv
import html
import io
import json
import re
from typing import Any
from urllib.parse import urlencode

from .db import GroundStore
from .status import REFRESH_SECONDS, _hhmmss, redact

KINDS = ("event", "action_receipt", "flight_playback", "command_queued", "order_fill", "dm_received")
HITL_KIND = "hitl_run"
ALL_KINDS = KINDS + (HITL_KIND,)
DEFAULT_LIMIT, MAX_LIMIT = 200, 500
_ASM_RE = re.compile(r"\b(asm[-_][A-Za-z0-9_\-]+)")
ORBIT_OUTCOMES = frozenset({"orbit", "success", "orbit_insertion", "orbit_achieved"})


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _asm(data: dict[str, Any], *texts: str) -> str:
    if data.get("assembly_id"):
        return redact(data["assembly_id"], 48)
    for t in texts:
        m = _ASM_RE.search(t or "")
        if m:
            return redact(m.group(1), 48)
    return ""


def normalise(kind: str, tick: int, at: str, data: dict[str, Any]) -> dict[str, Any]:
    """One display row for a stream packet's `data`."""
    sev, cat, msg = "info", kind, ""
    if kind == "event":
        sev = str(data.get("severity") or "info").lower()
        cat = str(data.get("category") or "event").lower()
        msg = str(data.get("message") or data.get("body") or "")
    elif kind == "action_receipt":
        msg = str(data.get("summary") or "")
        ok = bool(data.get("ok"))
        cat = "receipt"
        sev = "milestone" if ok and "ACHIEVED" in msg.upper() else ("ok" if ok else "failed")
        if data.get("created_id"):
            msg += f"  [{data['created_id']}]"
    elif kind == "flight_playback":
        cat = "flight"
        outcome = str(data.get("outcome") or "").lower()
        orbit = outcome in ORBIT_OUTCOMES or "orbit achieved" in str(data.get("diagnostic") or "").lower()
        sev = "milestone" if orbit else "warning"
        msg = f"{data.get('id') or ''} {outcome or '?'}: {data.get('diagnostic') or ''}".strip()
    elif kind == "command_queued":
        cat = "uplink"
        msg = (f"{data.get('command_id', '?')} queued for {data.get('target_node', '?')}, "
               f"pass tick {data.get('queued_for_pass_tick', '?')}, executes tick {data.get('execute_tick', '?')}")
    elif kind == "order_fill":
        cat = "market"
        msg = (f"{data.get('quantity', '?')} t {data.get('commodity', '?')} @ ${_num(data.get('price')) or 0:,.0f} "
               f"at {data.get('node_id', '?')} ({data.get('id', '')})")
    elif kind == "dm_received":
        cat = "comms"
        msg = f"DM from {data.get('sender_id') or data.get('from') or '?'}: {data.get('topic') or ''} {data.get('body') or ''}"
    return {
        "tick": int(tick), "at": at, "kind": kind, "severity": redact(sev, 16), "category": redact(cat, 24),
        "message": redact(msg, 400), "assembly": _asm(data, msg),
    }


def is_milestone(row: dict[str, Any]) -> bool:
    return row["severity"] == "milestone" or (row["kind"] == HITL_KIND and row["category"] == "hitl orbit")


def severity_class(row: dict[str, Any]) -> str:
    sev, cat = row["severity"], row["category"]
    if is_milestone(row):
        return "ok"
    msg = row["message"].lower()
    if sev in ("alert", "critical", "error", "failed", "serious") or any(w in msg for w in ("destroy", "shattered", "collision")):
        return "bad"
    if sev == "warning" or cat == "subsystem_fault":
        return "warn"
    return ""


def _hitl_rows(store: GroundStore, hitl: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out = []
    for e in hitl or []:
        if e.get("kind") != "HITL":
            continue
        row = store._fetchone("SELECT tick FROM stream_packets WHERE received_at >= ? ORDER BY received_at ASC LIMIT 1", (e["at"],))
        tick = int(row["tick"]) if row else int(store.get_cursor()["last_tick"] or 0)
        peri, apo = e.get("peri_km"), e.get("apo_km")
        size = f"{peri:,.0f} x {apo:,.0f} km" if peri is not None and apo is not None else ""
        out.append({
            "tick": tick, "at": e["at"], "kind": HITL_KIND, "severity": "milestone" if e["orbit"] else "info",
            "category": "hitl orbit" if e["orbit"] else "hitl test",
            "message": redact(f"HITL test-stand run: {e['vehicle']} {e['reason']} {size}. {e.get('diagnostic') or ''}", 400),
            "assembly": "",
        })
    return out


def query_events(
    store: GroundStore,
    hitl: list[dict[str, Any]] | None = None,
    kinds: tuple[str, ...] = ALL_KINDS,
    category: str = "",
    milestones_only: bool = False,
    before_tick: int | None = None,
    limit: int = DEFAULT_LIMIT,
) -> dict[str, Any]:
    limit = max(1, min(int(limit), MAX_LIMIT))
    stream_kinds = [k for k in kinds if k in KINDS]
    rows: list[dict[str, Any]] = []
    malformed = 0
    if stream_kinds:
        sql = (f"SELECT tick, kind, payload_json, received_at FROM stream_packets WHERE kind IN "
               f"({','.join('?' * len(stream_kinds))})")
        params: list[Any] = list(stream_kinds)
        if before_tick is not None:
            sql += " AND tick < ?"
            params.append(int(before_tick))
        # Filters on category/milestone need the parsed payload, so over-fetch then trim.
        sql += " ORDER BY tick DESC, seq DESC LIMIT ?"
        params.append(limit * (10 if (category or milestones_only) else 1) + 1)
        for r in store._fetchall(sql, tuple(params)):
            try:
                data = json.loads(r["payload_json"])
                if not isinstance(data, dict):
                    raise ValueError
            except (TypeError, ValueError):
                malformed += 1
                continue
            rows.append(normalise(r["kind"], r["tick"], r["received_at"], data))
    if HITL_KIND in kinds:
        rows += [h for h in _hitl_rows(store, hitl) if before_tick is None or h["tick"] < before_tick]
    if category:
        rows = [r for r in rows if r["category"] == category.lower()]
    if milestones_only:
        rows = [r for r in rows if is_milestone(r)]
    rows.sort(key=lambda r: (r["tick"], r["at"] or ""), reverse=True)
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "events": rows,
        "next_before_tick": rows[-1]["tick"] if more and rows else None,
        "malformed_skipped": malformed,
    }


def to_csv(result: dict[str, Any]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["tick", "utc", "kind", "severity", "category", "assembly", "message"])
    for r in result["events"]:
        w.writerow([r["tick"], r["at"], r["kind"], r["severity"], r["category"], r["assembly"], r["message"]])
    return buf.getvalue()


# ----------------------------------------------------------------------
# HTML
# ----------------------------------------------------------------------

def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v))


EVENTS_CSS = """
:root{--bg:#0a0c10;--fg:#e6e9ef;--muted:#8b93a3;--faint:#5b6372;--card:#11141a;--line:rgba(255,255,255,.06);
  --track:rgba(255,255,255,.07);--ok:#4ade80;--warn:#fbbf24;--bad:#f87171;--accent:#7aa2f7}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Roboto,sans-serif;
  -webkit-font-smoothing:antialiased;font-feature-settings:"tnum"}
.wrap{max-width:1360px;margin:0 auto;padding:40px 48px 32px}
header{display:flex;justify-content:space-between;align-items:flex-end;margin-bottom:24px;gap:24px}
h1{font-size:20px;font-weight:600;margin:0} .sub{color:var(--muted);font-size:13px;margin-top:6px}
nav a,.chip{color:var(--muted);text-decoration:none;font-size:12px;border:1px solid var(--line);border-radius:999px;padding:5px 12px;margin-left:6px;white-space:nowrap}
nav a:hover,.chip:hover{color:var(--fg)} .chip.on{color:var(--fg);border-color:var(--accent);background:rgba(122,162,247,.1)}
.filters{display:flex;flex-wrap:wrap;gap:8px 0;align-items:center;margin-bottom:18px} .filters .chip{margin:0 6px 0 0}
.filters .lbl{color:var(--faint);font-size:12px;margin:0 8px 0 14px} .filters .lbl:first-child{margin-left:0}
section{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:8px 24px 16px}
table{width:100%;border-collapse:collapse}
th{color:var(--faint);font-weight:500;font-size:12px;text-align:left;padding:12px 12px 8px 0;border-bottom:1px solid var(--line)}
td{padding:9px 12px 9px 0;border-bottom:1px solid var(--line);vertical-align:top} td.n{text-align:right;color:var(--muted);white-space:nowrap}
td.t{color:var(--faint);white-space:nowrap} td.msg{width:60%}
.sev{font-size:11px;font-weight:600;letter-spacing:.06em;border-radius:5px;padding:2px 8px;background:var(--track);color:var(--muted);white-space:nowrap}
.sev.ok{background:rgba(74,222,128,.12);color:var(--ok)} .sev.warn{background:rgba(251,191,36,.12);color:var(--warn)}
.sev.bad{background:rgba(248,113,113,.12);color:var(--bad)}
tr.ok td.msg{color:var(--ok)} .kind{color:var(--muted);font-size:12px} .asm{color:var(--muted);font-size:12px}
.empty{color:var(--faint);padding:24px 0} .pager{margin-top:16px;display:flex;justify-content:space-between;color:var(--faint);font-size:12px}
.pager a{color:var(--accent);text-decoration:none}
footer{color:var(--faint);font-size:12px;margin-top:28px;display:flex;justify-content:space-between}
"""


def render_events_html(result: dict[str, Any], params: dict[str, Any]) -> str:
    def link(**over: Any) -> str:
        q = {**params, **over}
        if "before_tick" not in over:
            q.pop("before_tick", None)
        q = {k: v for k, v in q.items() if v not in (None, "", 0, False)}
        return "?" + urlencode(q) if q else "?"

    cur_kind, cur_cat, ms = params.get("kind", ""), params.get("category", ""), bool(params.get("milestones"))
    kind_chips = "".join(
        f'<a class="chip{" on" if cur_kind == k else ""}" href="{_e(link(kind=k if cur_kind != k else ""))}">{_e(k.replace("_", " "))}</a>'
        for k in ALL_KINDS
    )
    cats = ["impact", "subsystem_fault", "launch", "logistics", "receipt", "flight", "market", "comms", "uplink"]
    cat_chips = "".join(
        f'<a class="chip{" on" if cur_cat == c else ""}" href="{_e(link(category=c if cur_cat != c else ""))}">{_e(c.replace("_", " "))}</a>'
        for c in cats
    )
    ms_chip = f'<a class="chip{" on" if ms else ""}" href="{_e(link(milestones="" if ms else 1))}">milestones only</a>'
    rows = "".join(
        f'<tr class="{severity_class(r)}"><td class="n">{r["tick"]}</td><td class="t">{_e(_hhmmss(r["at"]))}</td>'
        f'<td><span class="kind">{_e(r["kind"].replace("_", " "))}</span></td>'
        f'<td><span class="sev {severity_class(r)}">{_e(r["severity"])}</span> <span class="kind">{_e(r["category"].replace("_", " "))}</span></td>'
        f'<td class="msg">{_e(r["message"])}</td><td class="asm">{_e(r["assembly"])}</td></tr>'
        for r in result["events"]
    ) or '<tr><td colspan="6" class="empty">No events match.</td></tr>'
    nxt = result["next_before_tick"]
    nav = []
    if params.get("before_tick"):
        nav.append(f'<a href="{_e(link(before_tick=None))}">newest</a>')
    if nxt is not None:
        nav.append(f'<a href="{_e(link(before_tick=nxt))}">older →</a>')
    skipped = result["malformed_skipped"]
    pager = (f'<div class="pager"><span>{len(result["events"])} shown'
             f'{f" · {skipped} malformed packets skipped" if skipped else ""}</span><span>{" · ".join(nav)}</span></div>')
    q = {k: v for k, v in params.items() if v not in (None, "", 0, False)}
    csv_href = "/events.csv" + ("?" + urlencode(q) if q else "")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="{REFRESH_SECONDS * 3}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Events · ButtonsMissing</title><style>{EVENTS_CSS}</style></head><body><div class="wrap">
<header><div><h1>Event record</h1><div class="sub">everything the ledger has seen: events, receipts, flights, uplinks, fills, DMs, and HITL test-stand runs · newest first</div></div>
<nav><a href="{_e(csv_href)}">Download CSV</a><a href="/status">Status</a><a href="/ranks">Ranks</a></nav></header>
<div class="filters"><span class="lbl">kind</span>{kind_chips}</div>
<div class="filters"><span class="lbl">category</span>{cat_chips}<span class="lbl"></span>{ms_chip}</div>
<section><table><tr><th>tick</th><th>time</th><th>kind</th><th>severity</th><th>message</th><th>assembly</th></tr>{rows}</table>{pager}</section>
<footer><span>Read-only view of the recorder ledger + launches.db · tokens redacted</span><span>refreshes every {REFRESH_SECONDS * 3}s</span></footer>
</div></body></html>"""


def render_recent_strip(rows: list[dict[str, Any]], compact: bool) -> str:
    items = "".join(
        f'<li class="{severity_class(r)}"><span class="et">t{r["tick"]}</span>'
        f'<span class="em">{_e(r["message"][:110] + ("…" if len(r["message"]) > 110 else ""))}</span></li>'
        for r in rows
    ) or '<li class="dimc">no events yet</li>'
    title = '<h2>Recent events<span><a href="/events">all events →</a></span></h2>' if compact else '<h2>RECENT EVENTS · <a href="/events">ALL →</a></h2>'
    return f'<section class="recent">{title}<ul class="evl">{items}</ul></section>'
