"""Launches panel data: HITL flight-stand runs + live flights (issue: "launches on the dashboard").

HITL flight-stand runs are stateless HTTP calls, so they never reach the stream
or flight_logs. This module imports the result files the team saves
(``test_stand_result*.json`` in HITL_RESULTS_DIR, default ~/hitl5-prep) into a
separate ``launches.db`` next to the ledger, one row per run keyed on a content
hash. The directory is only read; rows are never deleted, so a run whose file is
later overwritten stays on the board. LIVE launches come from the ledger's
flight_logs (flight_playback), read-only. The recorder's ledger DB is never written.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from .db import GroundStore

RESULT_GLOB = re.compile(r"^test_stand_result(.*)\.json$")
DEFAULT_RESULTS_DIR = os.path.expanduser("~/hitl5-prep")
STARTER_BLUEPRINT = "bp_starter_lifter_mk1"
DEFAULT_HITL_BLUEPRINT = "bp-37389"   # runs 1-4 (bm-cal-1); request files carried a placeholder
VEHICLE_NAMES = {STARTER_BLUEPRINT: "Starter Lifter", "bp-37389": "bm-cal-1"}
REQUEST_MATCH_WINDOW_S = 900          # a request file describes a result saved within 15 min after it
ORBIT_OUTCOMES = frozenset({"orbit", "success", "orbit_insertion", "orbit_achieved"})
MAX_ROWS = 8

SCHEMA = """
CREATE TABLE IF NOT EXISTS hitl_runs (
    content_hash   TEXT PRIMARY KEY,
    file_name      TEXT NOT NULL,
    saved_at       TEXT NOT NULL,
    blueprint_id   TEXT NOT NULL,
    phase          TEXT NOT NULL,
    payload_t      REAL,
    outcome        TEXT NOT NULL,
    diagnostic     TEXT NOT NULL,
    apo_m          REAL,
    peri_m         REAL,
    peak_q_pa      REAL,
    peak_g         REAL,
    dv_ms          REAL,
    prop_used_t    REAL,
    fee_usd        REAL,
    flight_time_s  REAL,
    script_sha12   TEXT NOT NULL DEFAULT ''
)
"""


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _clean(text: Any, limit: int) -> str:
    return re.sub(r"(sr-[A-Za-z0-9_\-]{6,}|Bearer\s+\S+)", "[redacted]", str(text or ""))[:limit]


def is_orbit(outcome: str, diagnostic: str = "") -> bool:
    return outcome.strip().lower() in ORBIT_OUTCOMES or "orbit achieved" in diagnostic.lower()


def short_reason(outcome: str, diagnostic: str) -> str:
    if is_orbit(outcome, diagnostic):
        return "ORBIT"
    if "suborbital" in diagnostic.lower():
        return "SUBORBITAL"
    return (outcome or "unknown").replace("_", " ").upper()[:16]


class LaunchLog:
    def __init__(self, results_dir: str, db_path: str):
        self.results_dir = results_dir
        self._lock = threading.Lock()
        self._signature: tuple | None = None
        self.skipped: list[str] = []
        self._db = sqlite3.connect(db_path or ":memory:", check_same_thread=False)
        self._db.execute(SCHEMA)
        self._db.commit()

    # ---------------------------------------------------------------- import
    def _listing(self) -> list[tuple[str, int, int]]:
        try:
            names = os.listdir(self.results_dir)
        except OSError:
            return []
        out = []
        for n in names:
            if RESULT_GLOB.match(n) or n.startswith("test_stand_request"):
                try:
                    st = os.stat(os.path.join(self.results_dir, n))
                except OSError:
                    continue
                out.append((n, st.st_mtime_ns, st.st_size))
        return sorted(out)

    def _request_for(self, stem: str, result_mtime: float) -> dict[str, Any]:
        for cand in (stem, re.sub(r"\d+$", "", stem), ""):
            path = os.path.join(self.results_dir, f"test_stand_request{cand}.json")
            try:
                req_mtime = os.stat(path).st_mtime
                if not (0 <= result_mtime - req_mtime <= REQUEST_MATCH_WINDOW_S):
                    continue
                with open(path, encoding="utf-8") as fh:
                    req = json.load(fh)
                return req if isinstance(req, dict) else {}
            except (OSError, ValueError):
                continue
        return {}

    def scan(self) -> None:
        """Import new result files. Cheap no-op unless names/mtimes/sizes changed."""
        with self._lock:
            listing = self._listing()
            sig = tuple(listing)
            if sig == self._signature:
                return
            self._signature = sig
            skipped = []
            for name, mtime_ns, _size in listing:
                m = RESULT_GLOB.match(name)
                if not m:
                    continue
                path = os.path.join(self.results_dir, name)
                try:
                    with open(path, "rb") as fh:
                        raw = fh.read()
                    res = json.loads(raw)
                    if not isinstance(res, dict) or not res.get("outcome"):
                        raise ValueError("no outcome")
                except (OSError, ValueError) as exc:
                    skipped.append(f"{name}: {type(exc).__name__}")
                    continue
                digest = hashlib.sha256(raw).hexdigest()
                mtime = mtime_ns / 1e9
                req = self._request_for(m.group(1), mtime)
                bp = str(req.get("blueprint_id") or "")
                if not bp.startswith("bp"):
                    bp = STARTER_BLUEPRINT if "starter" in name.lower() else DEFAULT_HITL_BLUEPRINT
                script = req.get("script")
                self._db.execute(
                    "INSERT OR IGNORE INTO hitl_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        digest, name, datetime.fromtimestamp(mtime, timezone.utc).isoformat(), _clean(bp, 48),
                        _clean(res.get("phase") or req.get("phase") or "ascent", 24), _num(req.get("payload_mass_t")),
                        _clean(res.get("outcome"), 32), _clean(res.get("diagnostic"), 200),
                        _num(res.get("achieved_apoapsis_m")), _num(res.get("achieved_periapsis_m")),
                        _num(res.get("peak_q_pa")), _num(res.get("peak_g_load")), _num(res.get("delta_v_expended_ms")),
                        _num(res.get("propellant_used_t")), _num(res.get("fee_charged_usd")), _num(res.get("flight_time_s")),
                        hashlib.sha256(script.encode()).hexdigest()[:12] if isinstance(script, str) else "",
                    ),
                )
            self._db.commit()
            self.skipped = skipped

    # ---------------------------------------------------------------- summary
    def hitl_entries(self) -> list[dict[str, Any]]:
        """Every imported HITL run, newest first (same shape as summary entries)."""
        return [e for e in self.summary(None, limit=None)["entries"] if e["kind"] == "HITL"]

    def summary(self, store: GroundStore | None, limit: int | None = MAX_ROWS) -> dict[str, Any]:
        self.scan()
        cur = self._db.execute("SELECT * FROM hitl_runs ORDER BY saved_at DESC")
        cols = [c[0] for c in cur.description]
        entries = []
        for row in (dict(zip(cols, r)) for r in cur.fetchall()):
            entries.append(
                {
                    "kind": "HITL",
                    "at": row["saved_at"],
                    "vehicle": VEHICLE_NAMES.get(row["blueprint_id"], row["blueprint_id"]),
                    "blueprint_id": row["blueprint_id"],
                    "payload_t": row["payload_t"],
                    "outcome": row["outcome"],
                    "orbit": is_orbit(row["outcome"], row["diagnostic"]),
                    "reason": short_reason(row["outcome"], row["diagnostic"]),
                    "diagnostic": row["diagnostic"],
                    "apo_km": None if row["apo_m"] is None else row["apo_m"] / 1000,
                    "peri_km": None if row["peri_m"] is None else row["peri_m"] / 1000,
                    "peak_q_kpa": None if row["peak_q_pa"] is None else row["peak_q_pa"] / 1000,
                    "peak_g": row["peak_g"],
                    "dv_ms": row["dv_ms"],
                    "prop_used_t": row["prop_used_t"],
                    "fee_usd": row["fee_usd"],
                    "script_sha12": row["script_sha12"],
                    "file": row["file_name"],
                }
            )
        tests = list(entries)
        if store is not None:
            for f in store._fetchall(
                "SELECT f.flight_id, f.tick, f.assembly_id, f.outcome, f.diagnostic, f.achieved_apoapsis_m, "
                "f.achieved_periapsis_m, f.payload_json, (SELECT MIN(received_at) FROM stream_packets p "
                "WHERE p.tick >= f.tick) AS at FROM flight_logs f ORDER BY f.tick DESC LIMIT ?",
                (MAX_ROWS,),
            ):
                try:
                    data = json.loads(f["payload_json"] or "{}")
                except ValueError:
                    data = {}
                apo, peri, q = _num(f["achieved_apoapsis_m"]), _num(f["achieved_periapsis_m"]), _num(data.get("peak_q_pa"))
                outcome, diag = str(f["outcome"] or ""), str(f["diagnostic"] or "")
                entries.append(
                    {
                        "kind": "LIVE", "at": f["at"] or "", "tick": f["tick"], "vehicle": _clean(f["assembly_id"], 40),
                        "outcome": _clean(outcome, 32), "orbit": is_orbit(outcome, diag), "reason": short_reason(outcome, diag),
                        "diagnostic": _clean(diag, 200), "apo_km": None if apo is None else apo / 1000,
                        "peri_km": None if peri is None else peri / 1000, "peak_q_kpa": None if q is None else q / 1000,
                        "peak_g": _num(data.get("peak_g_load")), "fee_usd": None, "flight_id": _clean(f["flight_id"], 40),
                    }
                )
        entries.sort(key=lambda e: e["at"] or "", reverse=True)
        peris = [e["peri_km"] for e in entries if e["peri_km"] is not None]
        return {
            "entries": entries[:limit] if limit else entries,
            "tests": len(tests),
            "test_orbits": sum(e["orbit"] for e in tests),
            "live": sum(1 for e in entries if e["kind"] == "LIVE"),
            "spent_usd": sum(e["fee_usd"] or 0 for e in tests),
            "best_peri_km": max(peris) if peris else None,
            "skipped_files": list(self.skipped),
        }


def default_launches_db(ledger_db_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(ledger_db_path)), "launches.db")


# ----------------------------------------------------------------------
# Panel (server-rendered; styles in status.FLOOR_CSS / COMPACT_CSS)
# ----------------------------------------------------------------------

def _e(v: Any) -> str:
    return html.escape("n/a" if v is None or v == "" else str(v))


def _km(v: float | None) -> str:
    return "?" if v is None else f"{v:,.0f}"


def render_launches(lz: dict[str, Any] | None, compact: bool, usd, hhmm) -> str:
    lz = lz or {"entries": [], "tests": 0, "test_orbits": 0, "live": 0, "spent_usd": 0, "best_peri_km": None}
    best = lz["best_peri_km"]
    meta = (
        f"{lz['tests']} test{'s' if lz['tests'] != 1 else ''} ({lz['test_orbits']} orbit) · {usd(lz['spent_usd'])} spent · "
        f"{lz['live']} live · best periapsis {'n/a' if best is None else f'{best:,.0f} km'}"
    )
    def row(e: dict[str, Any]) -> str:
        payload = "" if e.get("payload_t") in (None, 0) else f' <span class="lsub">+{e["payload_t"]:g} t</span>'
        q = "?" if e["peak_q_kpa"] is None else f"{e['peak_q_kpa']:.0f} kPa"
        g = "?" if e["peak_g"] is None else f"{e['peak_g']:.1f} g"
        fee = "—" if e["fee_usd"] is None else usd(e["fee_usd"])
        kind = "LIVE" if e["kind"] == "LIVE" else "HITL TEST"
        return (
            f'<tr class="{"live" if e["kind"] == "LIVE" else ""}"><td><span class="lkind {e["kind"].lower()}">{kind}</span></td>'
            f'<td><b>{_e(e["vehicle"])}</b>{payload}</td>'
            f'<td><span class="lbadge {"ok" if e["orbit"] else "bad"}" title="{_e(e["diagnostic"])}">{_e(e["reason"])}</span></td>'
            f'<td class="ln">{_km(e["peri_km"])} × {_km(e["apo_km"])} km</td><td class="ln">{_e(q)}</td>'
            f'<td class="ln">{_e(g)}</td><td class="ln">{_e(fee)}</td><td class="ln lsub">{_e(hhmm(e["at"]))}</td></tr>'
        )

    rows = "".join(row(e) for e in lz["entries"]) or '<tr><td colspan="8" class="lsub">no launches yet</td></tr>'
    head = (
        '<tr><th>kind</th><th>vehicle</th><th>outcome</th><th class="ln">peri × apo</th>'
        '<th class="ln">max-Q</th><th class="ln">peak g</th><th class="ln">fee</th><th class="ln">saved</th></tr>'
    )
    title = f"<h2>Launches<span>{_e(meta)}</span></h2>" if compact else f"<h2>LAUNCHES · {_e(meta.upper())}</h2>"
    return f'<section class="launches">{title}<table class="ltable">{head}{rows}</table></section>'
