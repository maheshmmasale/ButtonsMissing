"""Every input the launch go/no-go needs, each tagged with its source and the tick it was read at.

    python3 -m economy.launch_inputs        (from economy/) prints the table

Reads files on disk only. Sources, in order of preference:
  edward    Edward's ground-segment service, GET /query/telemetry and /query/receipts on its own
            $0 cache. Only used when GROUND_SEGMENT_URL is set (and INTERNAL_API_KEY if it needs one);
            the service runs on Azure and writes nothing into this checkout.
  recorder  data/stream.jsonl, data/whoami.jsonl, data/leaderboard.jsonl, data/catalog.json
A field nobody provides has value None and source MISSING. Nothing is defaulted here.
"""
import json
import os
import re
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

DATA = Path(__file__).resolve().parent.parent / "data"
ROCKET = "asm_starter_lifter_1"
FUEL_NEEDED_T = {"lox": 415.0, "lch4": 91.0, "lh2": 16.0}   # /quickstart full load
STALE_TICKS = 20


@dataclass
class Inp:
    value: object
    source: str
    tick: int | None = None      # None = static (does not go stale)
    note: str = ""
    max_age_ticks: int = STALE_TICKS

    @property
    def missing(self):
        return self.value is None


MISSING = lambda note: Inp(None, "MISSING", None, note)


def _jsonl(name):
    p = DATA / name
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


def _edward():
    """(pulse_data, whoami, receipts, error) from Edward's service, or Nones when it is not configured."""
    url = os.environ.get("GROUND_SEGMENT_URL", "").rstrip("/")
    if not url:
        return None, None, None, "GROUND_SEGMENT_URL not set, so Edward's pipeline was not read"
    def get(path):
        req = urllib.request.Request(url + path, headers={"X-Internal-Key": os.environ.get("INTERNAL_API_KEY", "")})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.load(r)
    try:
        t = get("/query/telemetry")
        pulse = t.get("latest_telemetry") or {}
        receipts = [{"tick": r.get("tick"), "ok": bool(r.get("ok")), "summary": r.get("summary")} for r in get("/query/receipts?limit=500").get("receipts", [])]
        return pulse.get("data", pulse) or None, t.get("whoami"), receipts, None
    except Exception as exc:
        return None, None, None, f"Edward's pipeline unreachable ({exc})"


def gather(now: float | None = None) -> dict:
    now = now or time.time()
    stream = _jsonl("stream.jsonl")
    pulses = [r for r in stream if r["packet"]["kind"] == "telemetry_pulse"]
    receipts = [{"tick": r["packet"]["tick"], **r["packet"]["data"]} for r in stream if r["packet"]["kind"] == "action_receipt"]
    whoamis, boards = _jsonl("whoami.jsonl"), [b for b in _jsonl("leaderboard.jsonl") if (b.get("row") or {}).get("score")]
    e_pulse, e_who, e_receipts, e_err = _edward()
    out = {"_notes": [e_err] if e_err else []}

    # --- tick clock: measured from our own receive timestamps
    spt, tick_now = None, None
    if len(pulses) >= 2:
        a, b = pulses[-min(len(pulses), 120)], pulses[-1]
        if b["packet"]["tick"] > a["packet"]["tick"]:
            spt = (b["recv_ts"] - a["recv_ts"]) / (b["packet"]["tick"] - a["packet"]["tick"])
        tick_now = b["packet"]["tick"] + (int((now - b["recv_ts"]) / spt) if spt else 0)
    out["seconds_per_tick"] = Inp(spt, "recorder:stream.jsonl (measured)", None) if spt else MISSING("need two recorded pulses")
    out["tick_now"] = Inp(tick_now, "recorder:stream.jsonl + clock", tick_now) if tick_now is not None else MISSING("no pulses recorded")

    # --- latest pulse: Edward's if it is at least as fresh, else ours
    ours = pulses[-1]["packet"]["data"] if pulses else None
    pulse, psrc = ours, "recorder:stream.jsonl telemetry_pulse"
    if e_pulse and (not ours or (e_pulse.get("tick") or 0) >= ours.get("tick", 0)):
        pulse, psrc = e_pulse, "edward:/query/telemetry latest_telemetry"
    ptick = pulse.get("tick") if pulse else None
    P = lambda v, missing_note="", note="": Inp(v, psrc, ptick, note) if v is not None else MISSING(missing_note or "not in telemetry_pulse")
    out["cash_usd"] = P(pulse.get("cash")) if pulse else MISSING("no pulse")
    out["debt_usd"] = P(pulse.get("credit_debt")) if pulse else MISSING("no pulse")
    w = (pulse or {}).get("home_weather") or {}
    for k in ("clearance", "lightning_risk", "wind_shear_ms", "cloud_cover", "next_clear_eta_ticks"):
        out[k] = P(w.get(k), f"home_weather.{k} absent")
    # The rocket is whatever sits on an Earth pad: the first lifter was lost and its replacement has a new id.
    # shortcut: with several vehicles on the pad this takes the original id, else the first; pass an id in when we own two
    pad = [a for a in (pulse or {}).get("assemblies", []) if str(a.get("node_id", "")).startswith("earth")]
    rocket = next((a for a in pad if a.get("assembly_id") == ROCKET), pad[0] if pad else None)
    rid = rocket["assembly_id"] if rocket else ROCKET
    out["rocket_id"] = P(rid) if rocket else MISSING("no assembly on an Earth pad")
    out["rocket_present"] = P(bool(rocket) and not rocket.get("in_transit") and str(rocket.get("node_id", "")).startswith("earth"),
                              "rocket not on the pad" if not rocket else "") if pulse else MISSING("no pulse")
    out["fuel_total_t"] = P(rocket.get("fuel_t"), note="the stream reports total tonnes only") if rocket else MISSING("no rocket on an Earth pad in telemetry")
    out["fuel_by_propellant_t"] = MISSING("lox/lch4/lh2 split is not in the stream; only the billed telemetry endpoint has it")
    out["rocket_health"] = P(rocket.get("health")) if rocket else MISSING("no rocket on an Earth pad in telemetry")

    # --- NEV and its parts: leaderboard row (60 s), whoami as fallback
    who = (e_who or (whoamis[-1]["whoami"] if whoamis else None)) or {}
    wsrc = "edward:/query/telemetry whoami" if e_who else "recorder:whoami.jsonl"
    if boards:
        b, sc = boards[-1], boards[-1]["row"]["score"]
        # the leaderboard row is polled every 60 s (about 24 ticks), so it gets a longer shelf life than the per-tick pulse
        out["nev_usd"] = Inp(sc.get("net_economic_value"), "recorder:leaderboard.jsonl", b.get("tick"), max_age_ticks=60)
        out["fleet_value_usd"] = Inp(sc.get("fleet_value"), "recorder:leaderboard.jsonl", b.get("tick"), "whole fleet; today that is the one rocket", 60)
        out["nev_parts"] = Inp({k: sc.get(k) for k in ("cash", "escrowed_cash", "fleet_value", "infrastructure_value", "inventory_value",
                                                       "earth_pads_and_boosters_value", "credit_debt")}, "recorder:leaderboard.jsonl", b.get("tick"))
    else:
        out["nev_usd"] = Inp(who.get("net_economic_value"), wsrc, who.get("tick")) if who else MISSING("no whoami or leaderboard row")
        out["fleet_value_usd"] = MISSING("needs the leaderboard row (recorder polls it every 60 s)")
        out["nev_parts"] = MISSING("needs the leaderboard row")

    # --- launch corridor: static
    port = who.get("home_spaceport") or {}
    if not port and (DATA / "catalog.json").exists():
        cat = json.loads((DATA / "catalog.json").read_text())
        port = next((s for s in cat.get("earth_spaceports", []) if s.get("id") == (pulse or {}).get("home_spaceport_id")), {})
        wsrc = "recorder:catalog.json"
    for k in ("min_azimuth_deg", "max_azimuth_deg"):
        out[k] = Inp(port.get(k), wsrc + " home_spaceport (static)", None) if port.get(k) is not None else MISSING("home spaceport record not found")

    # --- flight software and qualification: only visible as action receipts
    rc = (e_receipts or []) + receipts
    rsrc = "action_receipt (edward + recorder)" if e_receipts else "recorder:stream.jsonl action_receipt"
    # A bind only counts for the rocket that is here now: it must name it and be newer than the last tick the
    # rocket was absent (the first lifter was lost at tick 1766; its old binds must not clear a replacement).
    since = 0
    for r in pulses:
        if not any(a.get("assembly_id") == rid for a in r["packet"]["data"].get("assemblies", [])):
            since = r["packet"]["tick"]
    def last_ok(pattern, this_rocket=False):
        hits = [r for r in rc if r.get("ok") and re.search(pattern, r.get("summary") or "", re.I)
                and (not this_rocket or (rocket and rid in r["summary"] and (r.get("tick") or 0) > since))]
        return max(hits, key=lambda r: r.get("tick") or 0) if hits else None
    # wording seen live: "bound Ascent GNC '..' to <id>" and "bound Edge Site Autonomy '..' to <id>"
    for key, pat, mine in (("software_uploaded", r"uploaded Ascent", False), ("software_bound", r"bound Ascent", True),
                           ("site_autonomy_bound", r"bound .*Site Autonomy", True)):
        hit = last_ok(pat, mine)
        out[key] = Inp(True, rsrc, None, hit["summary"][:90]) if hit else MISSING(
            f"no matching receipt for the rocket on the pad{f' since tick {since}' if mine and since else ''}; confirm with flight team")
    out["site_autonomy_qualified"] = MISSING("autonomy-stand results are HTTP replies to whoever ran them, not in the stream; ask flight team")
    out["qualification_runs_passed"] = MISSING("test-stand results are HTTP replies to whoever ran them, not in the stream; ask flight team")
    out["receipts"] = Inp(rc, rsrc, None)
    return out


def stale(inp: Inp, tick_now) -> bool:
    return inp.tick is not None and tick_now is not None and tick_now - inp.tick > inp.max_age_ticks


if __name__ == "__main__":
    g = gather()
    now = g["tick_now"].value
    for note in g.pop("_notes"):
        print("NOTE:", note)
    for k, v in g.items():
        if k in ("receipts", "nev_parts"):
            continue
        flag = "MISSING" if v.missing else "STALE" if stale(v, now) else "ok"
        print(f"{flag:8}{k:28}{str(v.value)[:22]:24}{'tick ' + str(v.tick) if v.tick is not None else 'static':12}{v.source}  {v.note}")
