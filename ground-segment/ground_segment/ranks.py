"""Leaderboard page (/ranks): where we stand against every other company.

Data comes from the PUBLIC, $0 ``GET /v1/leaderboard`` (no token sent, so no
own-row unredaction and nothing metered). It is fetched at most once per
``FETCH_MIN_INTERVAL_S`` on page view, never retried, and each new tick's board
is kept in a separate SQLite file (``ranks.db`` next to the ledger) for the rank
history chart. The recorder's ledger DB is never written.
"""

from __future__ import annotations

import html
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable

from .status import REFRESH_SECONDS, _hhmmss, _usd, redact

LEADERBOARD_PATH = "/v1/leaderboard"
FETCH_MIN_INTERVAL_S = 30.0
FETCH_TIMEOUT_S = 5.0
START_NEV_USD = 4_159_271.12  # every company's whoami NEV at match start (astrokit/nev.py)
HISTORY_POINTS = 240

SCHEMA = """
CREATE TABLE IF NOT EXISTS board_rows (
    tick        INTEGER NOT NULL,
    company_id  TEXT    NOT NULL,
    name        TEXT    NOT NULL,
    rank        INTEGER NOT NULL,
    nev         REAL    NOT NULL,
    orbit       INTEGER NOT NULL,
    fetched_at  TEXT    NOT NULL,
    PRIMARY KEY (tick, company_id)
)
"""


def _http_get_json(url: str) -> dict[str, Any]:
    import httpx

    r = httpx.get(url, timeout=FETCH_TIMEOUT_S)
    r.raise_for_status()
    return r.json()


class Leaderboard:
    """Throttled fetch of the public board + local history."""

    def __init__(self, api_url: str, db_path: str, fetch: Callable[[str], dict[str, Any]] = _http_get_json):
        self.url = api_url.rstrip("/") + LEADERBOARD_PATH if api_url else ""
        self.fetch = fetch
        self._lock = threading.Lock()
        self._last_try = float("-inf")
        self.board: dict[str, Any] | None = None
        self.fetched_at: str | None = None
        self.error = ""
        self._db = sqlite3.connect(db_path, check_same_thread=False) if db_path else None
        if self._db:
            self._db.execute(SCHEMA)
            self._db.commit()

    def refresh(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            if not self.url or now - self._last_try < FETCH_MIN_INTERVAL_S:
                return
            self._last_try = now
            try:
                board = self.fetch(self.url)
                rows = board["leaderboard"]
                int(board["tick"])
            except Exception as exc:  # keep serving the last good board
                self.error = redact(f"{type(exc).__name__}: {exc}", 160)
                return
            self.board, self.error = board, ""
            self.fetched_at = datetime.now(timezone.utc).isoformat()
            if self._db:
                self._db.executemany(
                    "INSERT OR IGNORE INTO board_rows VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [
                        (int(board["tick"]), str(r["score"].get("company_id", "")), redact(r["score"].get("name"), 40),
                         int(r["rank"]), float(r["score"].get("net_economic_value") or 0.0),
                         int(bool(r["score"].get("earth_orbit_achieved"))), self.fetched_at)
                        for r in rows
                    ],
                )
                self._db.commit()

    def history(self, company_id: str) -> list[tuple[int, int, float]]:
        if not self._db or not company_id:
            return []
        rows = self._db.execute(
            "SELECT tick, rank, nev FROM board_rows WHERE company_id = ? ORDER BY tick DESC LIMIT ?",
            (company_id, HISTORY_POINTS),
        ).fetchall()
        return [(int(t), int(r), float(n)) for t, r, n in reversed(rows)]


def our_board_row(lb: Leaderboard, company_id: str) -> dict[str, Any] | None:
    """Our raw leaderboard score row (the server's live NEV and booked asset values), if listed."""
    for r in (lb.board or {}).get("leaderboard") or []:
        s = r.get("score") or {}
        if company_id and s.get("company_id") == company_id:
            return s
    return None


def build_ranks(lb: Leaderboard, company_id: str, launches: dict[str, Any] | None = None) -> dict[str, Any]:
    board = lb.board or {}
    teams = []
    for r in board.get("leaderboard") or []:
        s = r.get("score") or {}
        nev = float(s.get("net_economic_value") or 0.0)
        teams.append(
            {
                "rank": int(r.get("rank") or 0),
                "id": redact(s.get("company_id"), 32),
                "name": redact(s.get("name"), 40) or redact(s.get("company_id"), 32),
                "nev": nev,
                "delta": nev - START_NEV_USD,
                "orbit": bool(s.get("earth_orbit_achieved")),
                "boosters": int(s.get("booster_recovered_count") or 0),
                "ruds": int(s.get("rud_count") or 0),
                "revenue": float(s.get("beamed_power_revenue_usd") or 0) + float(s.get("orbital_compute_revenue_usd") or 0)
                + float(s.get("utility_revenue") or 0),
                "us": s.get("company_id") == company_id,
            }
        )
    teams.sort(key=lambda t: t["rank"])
    us = next((t for t in teams if t["us"]), None)
    above = next((t for t in reversed(teams) if us and t["rank"] < us["rank"]), None)
    return {
        "tick": board.get("tick"),
        "fetched_at": lb.fetched_at,
        "error": lb.error,
        "teams": teams,
        "us": us,
        "above": above,
        "history": lb.history(company_id),
        # from the ledger (LaunchLog.summary): live flights + test-stand runs; the board has no launch count
        "launches": None if launches is None else {k: launches.get(k) for k in ("live", "tests", "test_orbits", "spent_usd")},
    }


# ----------------------------------------------------------------------
# Rendering (server-side SVG, no JS; native <title> tooltips)
# ----------------------------------------------------------------------

def _e(v: Any) -> str:
    return html.escape("n/a" if v is None or v == "" else str(v))


def _signed(v: float) -> str:
    return ("+" if v >= 0 else "−") + _usd(abs(v))


def _nice_cap(teams: list[dict[str, Any]]) -> float:
    """Axis half-range: the 80th-percentile |change|, rounded up to 1/2/2.5/5 x 10^k.
    One runaway leader must not flatten everyone else's bar; bars past it are cut and labelled."""
    mags = sorted(abs(t["delta"]) for t in teams) or [0.0]
    raw = max(mags[min(len(mags) - 1, int(0.8 * len(mags)))], 50_000.0)
    k = 10 ** (len(str(int(raw))) - 1)
    return next(m * k for m in (1, 2, 2.5, 5, 10) if m * k >= raw)


def _diverging(teams: list[dict[str, Any]]) -> str:
    """Change in NEV since match start, one row per company in rank order."""
    row_h, label_w, w = 22, 190, 720
    plot_w = w - label_w - 66
    cap = _nice_cap(teams)
    lo = -cap if any(t["delta"] < 0 for t in teams) else 0.0
    hi = cap if any(t["delta"] > 0 for t in teams) else 0.0
    span = (hi - lo) or 1.0

    def x(v: float) -> float:
        return label_w + (max(lo, min(hi, v)) - lo) / span * plot_w

    x0 = x(0.0)
    h = row_h * len(teams) + 30
    out = [f'<svg class="chart" viewBox="0 0 {w} {h}" role="img" aria-label="Change in NEV since start by company">']
    for i, t in enumerate(teams):
        y = 24 + i * row_h
        if t["us"]:
            out.append(f'<rect class="hl" x="0" y="{y - 2}" width="{w}" height="{row_h}" rx="4"/>')
        xa, xb = sorted((x0, x(t["delta"])))
        cls = "pos" if t["delta"] >= 0 else "neg"
        tip = f'#{t["rank"]} {t["name"]}: NEV {_usd(t["nev"])} ({_signed(t["delta"])} vs start)' + (" · orbit" if t["orbit"] else "")
        cut = abs(t["delta"]) > cap
        out.append(
            f'<g><title>{_e(tip)}</title>'
            f'<rect class="hit" x="0" y="{y - 2}" width="{w}" height="{row_h}"/>'
            f'<text class="rk" x="30" y="{y + 11}" text-anchor="end">{t["rank"]}</text>'
            f'<text class="nm{" us" if t["us"] else ""}" x="40" y="{y + 11}">{_e(t["name"][:24])}</text>'
            + (f'<path class="orb" d="M{label_w - 14},{y + 3} l5,5 l-5,5 l-5,-5z"/>' if t["orbit"] else "")
            + f'<rect class="bar {cls}" x="{xa:.1f}" y="{y + 2}" width="{max(xb - xa, 1.5):.1f}" height="{row_h - 6}" rx="3"/>'
            + (f'<path class="cut" d="M{(xb - 9 if t["delta"] > 0 else xa + 5):.1f},{y + 17} l4,-16 M{(xb - 5 if t["delta"] > 0 else xa + 9):.1f},{y + 17} l4,-16"/>' if cut else "")
        )
        if cut and t["delta"] < 0:  # label inside the bar, right of the cut, clear of the names
            out.append(f'<text class="inbar" x="{xa + 18:.1f}" y="{y + 13}">{_e(_signed(t["delta"]))}</text>')
        elif cut or t["us"] or i < 3 or i >= len(teams) - 2:
            lx, anchor = (xb + 6, "start") if t["delta"] >= 0 else (xa - 6, "end")
            out.append(f'<text class="val" x="{lx:.1f}" y="{y + 13}" text-anchor="{anchor}">{_e(_signed(t["delta"]))}</text>')
        out.append("</g>")
    out.append(f'<line class="zero" x1="{x0:.1f}" x2="{x0:.1f}" y1="16" y2="{h - 8}"/>')
    out.append(f'<text class="axis" x="{x0:.1f}" y="11" text-anchor="middle">start</text>')
    for v in (lo, hi):
        if v:
            out.append(f'<text class="axis" x="{x(v):.1f}" y="11" text-anchor="{"start" if v < 0 else "end"}">{_e(_signed(v))}</text>')
    out.append("</svg>")
    return "".join(out)


def _strip(teams: list[dict[str, Any]]) -> str:
    """NEV of every company on one axis, split into reached-orbit / not-yet rows."""
    w, h, left, right = 520, 170, 92, 16
    cap = _nice_cap(teams)
    lo, hi = -cap, cap
    span = hi - lo

    def x(v: float) -> float:
        return left + (max(lo, min(hi, v - START_NEV_USD)) - lo) / span * (w - left - right)

    rows = {True: 50, False: 116}
    out = [f'<svg class="chart" viewBox="0 0 {w} {h}" role="img" aria-label="NEV by orbit status">']
    for orbit, y in rows.items():
        n = sum(1 for t in teams if t["orbit"] == orbit)
        out.append(f'<text class="nm" x="0" y="{y + 4}">{"in orbit" if orbit else "not yet"}</text>')
        out.append(f'<text class="axis" x="0" y="{y + 20}">{n} companies</text>')
        out.append(f'<line class="grid" x1="{left}" x2="{w - right}" y1="{y}" y2="{y}"/>')
    xs = x(START_NEV_USD)  # centre
    out.append(f'<line class="zero" x1="{xs:.1f}" x2="{xs:.1f}" y1="24" y2="{h - 22}"/>')
    out.append(f'<text class="axis" x="{xs:.1f}" y="16" text-anchor="middle">start</text>')
    placed: list[tuple[float, float]] = []
    for t in sorted(teams, key=lambda t: (t["us"], t["nev"])):
        cx, cy, k = x(t["nev"]), float(rows[t["orbit"]]), 0
        base_x = cx
        while any(abs(cx - px) < 9 and abs(cy - py) < 9 for px, py in placed):  # beeswarm inside a +-18 px band
            k += 1
            cy = rows[t["orbit"]] + (9 * (((k % 5) + 1) // 2) * (-1 if (k % 5) % 2 else 1))
            cx = base_x + 9 * (k // 5)
        placed.append((cx, cy))
        tip = f'#{t["rank"]} {t["name"]}: {_usd(t["nev"])}'
        out.append(
            f'<g><title>{_e(tip)}</title><circle class="dot{" us" if t["us"] else ""}" cx="{cx:.1f}" cy="{cy:.1f}" r="{6 if t["us"] else 4}"/></g>'
        )
        if t["us"]:
            out.append(f'<text class="val" x="{cx - 10:.1f}" y="{cy + 4:.1f}" text-anchor="end">us</text>')
    for v, anchor in ((lo, "start"), (hi, "end")):
        out.append(f'<text class="axis" x="{left if v < 0 else w - right}" y="{h - 4}" text-anchor="{anchor}">{_e(_signed(v))}{" or less" if v < 0 else "+"}</text>')
    out.append("</svg>")
    return "".join(out)


def _history(points: list[tuple[int, int, float]], n_teams: int) -> str:
    if len(points) < 2:
        return '<p class="empty">Rank history builds up as the page is viewed (one board snapshot per tick, at most every 30 s).</p>'
    w, h, left, bottom = 560, 170, 34, 22
    t0, t1 = points[0][0], points[-1][0]
    worst = max(n_teams, max(p[1] for p in points))

    def x(t: int) -> float:
        return left + (t - t0) / ((t1 - t0) or 1) * (w - left - 10)

    def y(r: int) -> float:
        return 10 + (r - 1) / ((worst - 1) or 1) * (h - bottom - 10)

    pts = " ".join(f"{x(t):.1f},{y(r):.1f}" for t, r, _ in points)
    out = [f'<svg class="chart" viewBox="0 0 {w} {h}" role="img" aria-label="Our rank over time">']
    for r in sorted({1, max(1, worst // 2), worst}):
        out.append(f'<line class="grid" x1="{left}" x2="{w - 10}" y1="{y(r):.1f}" y2="{y(r):.1f}"/>'
                   f'<text class="axis" x="{left - 6}" y="{y(r) + 4:.1f}" text-anchor="end">#{r}</text>')
    out.append(f'<polyline class="line" points="{pts}"/>')
    for t, r, nev in points[-1:]:
        out.append(f'<g><title>tick {t}: #{r}, {_e(_usd(nev))}</title><circle class="dot us" cx="{x(t):.1f}" cy="{y(r):.1f}" r="5"/></g>'
                   f'<text class="val" x="{x(t) - 8:.1f}" y="{y(r) - 10:.1f}" text-anchor="end">#{r}</text>')
    out.append(f'<text class="axis" x="{left}" y="{h - 4}">tick {t0}</text>'
               f'<text class="axis" x="{w - 10}" y="{h - 4}" text-anchor="end">tick {t1}</text></svg>')
    return "".join(out)


def _milestones(teams: list[dict[str, Any]]) -> str:
    n = len(teams) or 1
    items = [
        ("reached orbit", sum(t["orbit"] for t in teams)),
        ("recovered a booster", sum(t["boosters"] > 0 for t in teams)),
        ("earned revenue", sum(t["revenue"] > 0 for t in teams)),
        ("lost a vehicle (RUD)", sum(t["ruds"] > 0 for t in teams)),
        ("grew NEV past start", sum(t["delta"] > 0 for t in teams)),
    ]
    rows = "".join(
        f'<div class="mrow"><span>{_e(label)}</span><div class="track"><i style="width:{100 * c / n:.0f}%"></i></div><b>{c}</b></div>'
        for label, c in items
    )
    return f'<div class="mrows">{rows}</div><div class="s">of {len(teams)} companies</div>'


RANKS_CSS = """
:root{--bg:#0a0c10;--fg:#e6e9ef;--muted:#8b93a3;--faint:#5b6372;--card:#11141a;--line:rgba(255,255,255,.06);
  --track:rgba(255,255,255,.07);--pos:#3987e5;--neg:#e66767;--orbit:#0ca30c;--accent:#7aa2f7}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Roboto,sans-serif;
  -webkit-font-smoothing:antialiased;font-feature-settings:"tnum"}
.wrap{max-width:1360px;margin:0 auto;padding:40px 48px 32px}
header{display:flex;justify-content:space-between;align-items:flex-end;margin-bottom:32px;gap:24px}
h1{font-size:20px;font-weight:600;margin:0} .sub{color:var(--muted);font-size:13px;margin-top:6px}
nav a{color:var(--muted);text-decoration:none;font-size:12px;border:1px solid var(--line);border-radius:999px;padding:5px 12px;margin-left:6px}
nav a:hover{color:var(--fg)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:20px;margin-bottom:20px}
.tile,section{background:var(--card);border:1px solid var(--line);border-radius:12px}
.tile{padding:22px 24px} .k{color:var(--muted);font-size:12px}
.v{font-size:34px;font-weight:600;letter-spacing:-.02em;margin:8px 0 4px;line-height:1.1}
.v small{font-size:16px;color:var(--muted);font-weight:500}
.s{color:var(--faint);font-size:12px}
.grid{display:grid;grid-template-columns:1.45fr 1fr;gap:20px;align-items:start}
.col{display:flex;flex-direction:column;gap:20px}
section{padding:22px 24px}
h2{display:flex;justify-content:space-between;align-items:baseline;margin:0 0 14px;font-size:13px;font-weight:600}
h2 span{font-size:12px;font-weight:400;color:var(--faint)}
.legend{display:flex;gap:16px;font-size:12px;color:var(--muted);margin:-4px 0 10px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px;vertical-align:-1px}
.legend i.pos{background:var(--pos)} .legend i.neg{background:var(--neg)} .legend i.orb{background:var(--orbit);transform:rotate(45deg) scale(.8)}
.chart{display:block;width:100%;height:auto}
.chart text{font-size:12px;fill:var(--muted)} .chart .nm{fill:var(--fg)} .chart .nm.us{font-weight:700}
.chart .rk{fill:var(--faint)} .chart .val{fill:var(--fg);font-weight:500} .chart .axis{fill:var(--faint);font-size:11px}
.chart .inbar{fill:#fff;font-weight:600;font-size:11px}
.chart .cut{stroke:var(--card);stroke-width:2.5}
.chart .bar.pos{fill:var(--pos)} .chart .bar.neg{fill:var(--neg)} .chart .orb{fill:var(--orbit)}
.chart .hl{fill:rgba(122,162,247,.10)} .chart .hit{fill:transparent} .chart g:hover .hit{fill:rgba(255,255,255,.03)}
.chart .zero{stroke:#383835;stroke-width:2} .chart .grid{stroke:var(--line);stroke-width:1}
.chart .dot{fill:var(--pos);stroke:var(--card);stroke-width:2} .chart .dot.us{fill:var(--fg);stroke:var(--accent);stroke-width:3}
.chart .line{fill:none;stroke:var(--pos);stroke-width:2;stroke-linejoin:round}
.mrow{display:grid;grid-template-columns:150px 1fr 32px;gap:12px;align-items:center;margin:10px 0}
.mrow span{color:var(--muted);font-size:13px} .mrow b{text-align:right;font-weight:500}
.track{height:6px;background:var(--track);border-radius:99px;overflow:hidden} .track i{display:block;height:100%;background:var(--pos);border-radius:99px}
.empty{color:var(--faint);font-size:13px;margin:8px 0}
details{margin-top:20px} summary{cursor:pointer;color:var(--muted);font-size:13px}
table{width:100%;border-collapse:collapse;margin-top:12px;font-size:13px}
th{color:var(--faint);font-weight:500;text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}
td{padding:6px 8px;border-bottom:1px solid var(--line)} td.n{text-align:right} tr.us td{background:rgba(122,162,247,.08);font-weight:600}
.err{color:#ec835a;font-size:12px}
footer{color:var(--faint);font-size:12px;margin-top:32px;display:flex;justify-content:space-between}
@media (max-width:1100px){.tiles{grid-template-columns:1fr 1fr}.grid{grid-template-columns:1fr}}
"""


def render_ranks_html(r: dict[str, Any]) -> str:
    teams, us, above = r["teams"], r["us"], r["above"]
    n = len(teams)
    orbit_n = sum(t["orbit"] for t in teams)
    if us:
        tiles = [
            ("Our rank", f'#{us["rank"]} <small>of {n}</small>', f"ahead of {n - us['rank']} companies"),
            ("Our NEV", _e(_usd(us["nev"])), f"{_signed(us['delta'])} vs start"),
            ("Gap to next rank", _e(_usd(above["nev"] - us["nev"])) if above else "—",
             f"#{above['rank']} {above['name'][:22]}" if above else "we lead the board"),
            ("Companies in orbit", f"{orbit_n} <small>of {n}</small>", "including us" if us["orbit"] else "we're not in orbit yet"),
        ]
        lz = r.get("launches")
        if lz:
            tiles.append(("Our launches", f"{lz['live'] or 0} <small>live</small>",
                          f"{lz['tests'] or 0} test-stand runs ({lz['test_orbits'] or 0} orbit) · {_usd(lz['spent_usd'] or 0)} spent"))
    else:
        tiles = [("Our rank", "n/a", "company not on the board yet"), ("Companies", str(n), ""),
                 ("In orbit", str(orbit_n), ""), ("Board tick", _e(r["tick"]), "")]
    tile_html = "".join(
        f'<div class="tile"><div class="k">{_e(k)}</div><div class="v">{v}</div><div class="s">{_e(s)}</div></div>'
        for k, v, s in tiles
    )
    table = "".join(
        f'<tr class="{"us" if t["us"] else ""}"><td>{t["rank"]}</td><td>{_e(t["name"])}</td><td class="n">{_e(_usd(t["nev"]))}</td>'
        f'<td class="n">{_e(_signed(t["delta"]))}</td><td>{"yes" if t["orbit"] else ""}</td><td class="n">{t["boosters"]}</td>'
        f'<td class="n">{t["ruds"]}</td></tr>'
        for t in teams
    )
    err = f'<div class="err">leaderboard fetch failed: {_e(r["error"])} (showing last good board)</div>' if r["error"] else ""
    body = (
        f'<div class="tiles">{tile_html}</div><div class="grid">'
        f'<section><h2>Change in NEV since start<span>sorted by rank · bars past the axis are cut // and labelled</span></h2>'
        f'<div class="legend"><span><i class="pos"></i>above start</span><span><i class="neg"></i>below start</span>'
        f'<span><i class="orb"></i>reached orbit</span></div>{_diverging(teams)}</section>'
        f'<div class="col"><section><h2>Our rank over time<span>lower is better</span></h2>{_history(r["history"], n)}</section>'
        f'<section><h2>Orbit vs NEV<span>change since start · each dot is a company</span></h2>{_strip(teams)}</section>'
        f'<section><h2>Milestones across the field</h2>{_milestones(teams)}</section></div></div>'
        f'<details><summary>Full table ({n} companies)</summary><table><tr><th>#</th><th>Company</th><th>NEV</th>'
        f'<th>vs start</th><th>Orbit</th><th>Boosters</th><th>RUDs</th></tr>{table}</table></details>'
        if teams else '<section><p class="empty">No leaderboard yet.</p></section>'
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="{REFRESH_SECONDS * 6}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ranks · ButtonsMissing</title><style>{RANKS_CSS}</style></head><body><div class="wrap">
<header><div><h1>Leaderboard</h1><div class="sub">board tick {_e(r['tick'])} · {n} companies · fetched {_e(_hhmmss(r['fetched_at']))}</div>{err}</div>
<nav><a href="/status">Status</a><a href="/status?view=compact">Compact</a></nav></header>
{body}
<footer><span>Public GET {LEADERBOARD_PATH} ($0, no token), at most every {FETCH_MIN_INTERVAL_S:.0f}s · start NEV {_usd(START_NEV_USD)}</span>
<span>refreshes every {REFRESH_SECONDS * 6}s</span></footer>
</div></body></html>"""


def board_json(r: dict[str, Any]) -> str:
    return json.dumps({k: r[k] for k in ("tick", "fetched_at", "error", "teams", "history")})


def default_ranks_db(ledger_db_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(ledger_db_path or "./data/x.db")), "ranks.db")
