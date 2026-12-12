"""One-command orbit launch for anyone with the repo and the team token (#47).

    python3 scripts/launch.py --assembly asm-38246 --payload 0          # dry run (default)
    python3 scripts/launch.py --assembly asm-38246 --payload 0 --go     # live, asks for LAUNCH

Needs only SPACERACE_API_TOKEN (and optionally SPACERACE_API_URL); no recorder DB.
Talks to exactly three FREE endpoints, enforced by an allow-list:
  GET  /v1/company/whoami     weather gate, stream cursor, cash (polled <= every 10 s)
  GET  /v1/company/stream     receipts, telemetry_pulse, flight_playback (16-tick window)
and sends one batch per step (deterministic idempotency keys) through the
ActionGate seam (gate.DirectGate over client.SpaceRaceClient), the only code
allowed to POST actions (test_only_the_gate_posts_actions). It NEVER calls /v1/company/state or /v1/company/telemetry (metered).

The action bodies come from orbit_mission.first_orbit_mission (the same spec the
mission engine runs), so they are hash-checked and FDIR-guarded the same way.
Resume state: ~/.buttonsmissing/launch-<assembly>.json.

Note: --go goes through the ActionGate seam but NOT the control loop's dispatch checks
(kill switch, approvals): it is the manual path Dan asked for ("make it easy to launch
so Mahesh can do it"). Use one launcher at a time.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from astrokit import wire

from .orbit_mission import (
    QUALIFIED_ASCENT,
    QUALIFIED_FDIR,
    WEATHER_DAN,
    WEATHER_ISSUE_47,
    MissionRefused,
    WeatherRule,
    first_orbit_mission,
    sha12,
)

REPO = Path(__file__).resolve().parents[2]
ASCENT_FILES = {0.0: "astrokit/flight_sw/ascent_starter_0t.py", 10.0: "astrokit/flight_sw/ascent_starter_10t.py"}
FDIR_FILE = "astrokit/flight_sw/site_fdir_orbital.py"
DEFAULT_URL = "https://space-race.durableintel.com"
ALLOWED = {("GET", "/v1/company/whoami"), ("GET", "/v1/company/stream")}
WHOAMI_MIN_INTERVAL_S = 10.0
STREAM_POLL_S = 3.0
RECEIPT_TIMEOUT_S = 120.0
FLIGHT_TIMEOUT_S = 300.0
STATE_DIR = Path(os.path.expanduser("~/.buttonsmissing"))


class Stop(Exception):
    """A clean, explained stop. Nothing after this point was sent."""


class Api:
    def __init__(self, base_url: str, token: str, opener: Callable[..., Any] | None = None, sleep=time.sleep, clock=time.monotonic):
        self.base, self.token = base_url.rstrip("/"), token
        self.opener = opener or urllib.request.urlopen
        self.sleep, self.clock = sleep, clock
        self._last_whoami = float("-inf")
        self.calls: list[tuple[str, str]] = []

    def _req(self, method: str, path: str, query: dict[str, Any] | None = None, body: Any = None) -> Any:
        if (method, path) not in ALLOWED or wire.metered_kind(path, query) is not None:
            raise Stop(f"internal guard: {method} {path} is not on the free allow-list")
        url = self.base + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json", "Accept": "application/json"})
        self.calls.append((method, path))
        try:
            with self.opener(req, timeout=15) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise Stop(f"server said {exc.code} for {method} {path}: {detail}") from None
        except urllib.error.URLError as exc:
            raise Stop(f"could not reach {self.base} ({exc.reason}); check SPACERACE_API_URL / network") from None

    def whoami(self) -> dict[str, Any]:
        wait = WHOAMI_MIN_INTERVAL_S - (self.clock() - self._last_whoami)
        if wait > 0:
            self.sleep(wait)
        self._last_whoami = self.clock()
        return self._req("GET", "/v1/company/whoami")

    def stream(self, after_seq: int) -> list[dict[str, Any]]:
        return self._req("GET", "/v1/company/stream", {"after_seq": int(after_seq), "limit": 500}).get("packets") or []


def make_gate(base_url: str, token: str):
    """The production ActionGate: DirectGate over the async SpaceRaceClient (needs httpx)."""
    from .client import SpaceRaceClient
    from .config import Settings
    from .gate import DirectGate

    settings = Settings(spacerace_api_url=base_url, spacerace_api_token=token, spacerace_site_gate="",
                        database_url="", db_path="", host="127.0.0.1", port=0, control_tick_seconds=1.0,
                        internal_api_key="", anthropic_api_key="", durable_api_key="")
    return DirectGate(SpaceRaceClient(settings))


# ----------------------------------------------------------------------------- helpers
def weather_of(me: dict[str, Any]) -> dict[str, Any]:
    return ((me.get("home_spaceport") or {}).get("weather")) or {}


def weather_ok(wx: dict[str, Any], rule: WeatherRule) -> tuple[bool, str]:
    clr, sh, lt = str(wx.get("clearance") or "?").lower(), wx.get("wind_shear_ms"), wx.get("lightning_risk")
    desc = f"{clr}, shear {sh if sh is None else round(sh, 1)} m/s, lightning {lt if lt is None else round(100 * lt)}%"
    if clr not in rule.allowed:
        return False, f"HOLD: weather is {desc}; need {'/'.join(rule.allowed)}"
    if sh is None or sh >= rule.max_shear_ms:
        return False, f"HOLD: shear too high ({desc}; limit < {rule.max_shear_ms:g} m/s)"
    if lt is None or lt >= rule.max_lightning:
        return False, f"HOLD: lightning too high ({desc}; limit < {100 * rule.max_lightning:.0f}%)"
    return True, f"GO: {desc}"


def latest_assembly(api: Api, me: dict[str, Any], assembly_id: str) -> dict[str, Any] | None:
    seq = int(me.get("stream_latest_seq") or 0)
    pulses = [p for p in api.stream(max(0, seq - 60)) if p.get("kind") == "telemetry_pulse"]
    for p in reversed(pulses):
        for a in (p.get("data") or {}).get("assemblies") or []:
            if a.get("assembly_id") == assembly_id:
                return a
    return None


def step_key(assembly_id: str, step: dict[str, Any], attempt: int = 0) -> str:
    """Deterministic per (assembly, step, exact actions, attempt). attempt only moves after a refusal."""
    return wire.idempotency_key(f"bm-launch-{assembly_id}", f"{step['name']}-{sha12(json.dumps(step['actions'], sort_keys=True))}", attempt)


def find_receipt(packets: list[dict[str, Any]], contains: list[str]) -> dict[str, Any] | None:
    """First new receipt that mentions every `contains` string; any ok=false receipt is returned too."""
    for p in packets:
        if p.get("kind") != "action_receipt":
            continue
        d = p.get("data") or {}
        hay = f"{d.get('summary', '')} {d.get('created_id') or ''}"
        if not d.get("ok") or all(c in hay for c in contains):
            return {"seq": p.get("seq"), "tick": p.get("tick"), **d}
    return None


def find_flight(packets: list[dict[str, Any]], assembly_id: str) -> dict[str, Any] | None:
    for p in packets:
        d = p.get("data") or {}
        if p.get("kind") == "flight_playback" and d.get("assembly_id") == assembly_id and d.get("phase", "ascent") == "ascent":
            return {"seq": p.get("seq"), **{k: v for k, v in d.items() if k not in ("telemetry", "booster_telemetry")}}
    return None


def wait_for(api: Api, baseline: int, test: Callable[[list[dict[str, Any]]], Any], timeout_s: float, what: str) -> Any:
    deadline = api.clock() + timeout_s
    while True:
        hit = test(api.stream(baseline))
        if hit:
            return hit
        if api.clock() >= deadline:
            raise Stop(f"no {what} within {timeout_s:.0f} s. The action MAY have run: check the dashboard /events, "
                       "then re-run the same command (same keys: the server will not double-execute).")
        api.sleep(STREAM_POLL_S)


# ----------------------------------------------------------------------------- main flow
def run(args: argparse.Namespace, api: Api | None, gate: Any = None, out=print, ask=input) -> int:
    payload = float(args.payload)
    if payload not in ASCENT_FILES:
        raise Stop(f"--payload must be 0 or 10 (the HITL-qualified loads), got {args.payload}")
    asc_path = REPO / ASCENT_FILES[payload]
    ascent = asc_path.read_text(encoding="utf-8")
    fdir_path = Path(args.fdir) if args.fdir else REPO / FDIR_FILE
    if not fdir_path.exists():
        raise Stop(f"FDIR program not found at {fdir_path}. The next orbit must not fly without site autonomy (#45); "
                   "merge the FDIR PR or pass --fdir PATH.")
    fdir = fdir_path.read_text(encoding="utf-8")
    fdir_sha = args.fdir_sha or (sha12(fdir) if sha12(fdir) in QUALIFIED_FDIR else "")
    if not fdir_sha:
        raise Stop(f"FDIR {fdir_path.name} (sha12 {sha12(fdir)}) is not in QUALIFIED_FDIR (autonomy-stand qualified). "
                   "Qualify it (#45) or pass --fdir-sha <sha12> to assert it by hand.")
    weather = WEATHER_ISSUE_47 if args.weather == "issue47" else WEATHER_DAN
    try:
        spec = first_orbit_mission(ascent_source=ascent, fdir_source=fdir, fdir_sha12=fdir_sha,
                                   assembly_id=args.assembly, payload_t=payload, kits=args.kit or None, weather=weather)
    except MissionRefused as exc:
        raise Stop(f"refused: {exc}") from None

    state_path = STATE_DIR / f"launch-{args.assembly}.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    state.setdefault("done", {})
    state.setdefault("attempts", {})

    def save() -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, indent=1))
    steps = spec["steps"]

    out("ButtonsMissing orbit launch")
    out(f"  vehicle   {args.assembly}   payload {payload:g} t   -> {steps[-1]['actions'][0]['destination_node']} "
        f"az {steps[-1]['actions'][0]['launch_azimuth_deg']}")
    out(f"  ascent    {asc_path.name} sha12 {spec['ascent_sha12']} (HITL-qualified for {QUALIFIED_ASCENT[spec['ascent_sha12']]:g} t)")
    out(f"  FDIR      {fdir_path.name} sha12 {fdir_sha}{'' if fdir_sha in QUALIFIED_FDIR else '  (asserted by hand, NOT stand-qualified)'}")
    out(f"  weather   {'/'.join(weather.allowed)}, shear < {weather.max_shear_ms:g} m/s, lightning < {100 * weather.max_lightning:.0f}%, no override")

    if api is None:
        out("\nOFFLINE DRY RUN (no SPACERACE_API_TOKEN): planned batches, nothing sent:")
        for s in steps:
            out(f"  - {s['name']}: {json.dumps([{k: v for k, v in a.items() if k != 'source'} for a in s['actions']])}")
        return 0

    me = api.whoami()
    asm = latest_assembly(api, me, args.assembly)
    if asm is None:
        raise Stop(f"{args.assembly} is not in recent telemetry. Check the id (dashboard Fleet panel) and that it is on the pad.")
    if asm.get("in_transit") or (asm.get("health") or 0) < 0.9:
        raise Stop(f"{args.assembly} is not ready: in_transit={asm.get('in_transit')} health={asm.get('health')}")
    refuel = next(s for s in steps if s["name"] == "refuel")["actions"][0]
    need = sum(v for k, v in refuel.items() if k.endswith("_tonnes"))
    fuel = float(asm.get("fuel_t") or 0.0)
    if fuel >= need - 0.5:
        skip = {s["name"] for s in steps if s["name"].startswith("buy_") or s["name"] == "refuel"}
        fuel_txt = f"already fueled ({fuel:.1f} t of {need:.1f} t): skipping purchase and refuel"
    elif fuel > 0.5 and "refuel" not in state["done"]:
        raise Stop(f"{args.assembly} is partly fueled ({fuel:.1f} t of {need:.1f} t) and per-propellant levels are not "
                   "visible from free endpoints. Top it up by hand or ask the team before launching.")
    else:
        skip = set()
        fuel_txt = f"fuel {fuel:.1f} t -> will buy and load {need:.1f} t"
    ok, wx_txt = weather_ok(weather_of(me), weather)
    out(f"\nPre-flight checklist (tick {me.get('tick')}):")
    out(f"  [x] {args.assembly} on pad, health {100 * float(asm.get('health') or 0):.0f}%")
    out(f"  [x] {fuel_txt}")
    out(f"  [x] cash ${float(me.get('cash_usd') or 0):,.0f}")
    out(f"  [{'x' if ok else ' '}] weather now: {wx_txt}")
    done_txt = ", ".join(state["done"]) or "none"
    out(f"  steps already done (resume file {state_path}): {done_txt}")

    if not args.go:
        out("\nDRY RUN: nothing sent. Planned batches:")
        for s in steps:
            tag = "skip" if s["name"] in skip or s["name"] in state["done"] else "send"
            out(f"  [{tag}] {s['name']}: key {step_key(args.assembly, s, state['attempts'].get(s['name'], 0))}")
        out("Re-run with --go to launch.")
        return 0

    if not args.yes and ask("\nType LAUNCH to proceed: ").strip() != "LAUNCH":
        raise Stop("not confirmed; nothing sent")

    for s in steps:
        name = s["name"]
        if name in skip or name in state["done"]:
            out(f"- {name}: skipped ({'already fueled' if name in skip else 'done earlier'})")
            continue
        if name == "launch":
            out("- launch: waiting for weather ...")
            deadline = api.clock() + 60 * args.wait_weather
            while True:
                me = api.whoami()
                ok, wx_txt = weather_ok(weather_of(me), weather)
                if ok:
                    break
                if api.clock() >= deadline:
                    raise Stop(f"weather never cleared within {args.wait_weather:g} min ({wx_txt}). Re-run later; done steps are kept.")
                out(f"  {wx_txt}")
            out(f"  {wx_txt}")
        else:
            me = api.whoami()
        baseline = int(me.get("stream_latest_seq") or 0)
        key = step_key(args.assembly, s, state["attempts"].get(name, 0))
        try:
            resp = asyncio.run(gate.submit(key, s["actions"])) or {}
        except Exception as exc:  # rejected batch (400 unknown field, 402 cash, ...): nothing executed
            raise Stop(f"{name}: the server rejected the batch ({exc})") from None
        contains = s.get("receipt", {}).get("contains") or []
        if resp.get("deduplicated"):
            # Same key ran before (e.g. a re-run without the resume file): the server sends no new receipt.
            rec = find_receipt(list(reversed(api.stream(max(0, baseline - 400)))), contains)
            if rec is None:
                raise Stop(f"{name} already ran in an earlier attempt (server deduplicated it) and its receipt is no "
                           "longer in the 16-tick stream window, so success can't be proven. Check /events, then "
                           "continue by hand.")
        else:
            rec = wait_for(api, baseline, lambda pk: find_receipt(pk, contains), RECEIPT_TIMEOUT_S, f"receipt for {name}")
        if not rec.get("ok"):
            state["attempts"][name] = state["attempts"].get(name, 0) + 1
            save()
            raise Stop(f"{name} was refused by the server: {rec.get('summary')}. Fix the cause and re-run the same "
                       "command; this step will be retried under a new key, done steps are skipped.")
        out(f"- {name}: ok  {rec.get('summary', '')[:110]}{'  (deduplicated)' if resp.get('deduplicated') else ''}")
        if name == "launch":
            flight = wait_for(api, baseline, lambda pk: find_flight(pk, args.assembly), FLIGHT_TIMEOUT_S, "flight_playback")
            if str(flight.get("outcome")).lower() != "success":
                state["done"][name] = {"seq": rec.get("seq"), "flight": flight.get("id"), "outcome": flight.get("outcome")}
                save()
                raise Stop(f"flight {flight.get('id')} ended '{flight.get('outcome')}': {flight.get('diagnostic')}")
            out(f"\nORBIT: {flight.get('id')} {float(flight.get('achieved_periapsis_m') or 0) / 1000:.1f} x "
                f"{float(flight.get('achieved_apoapsis_m') or 0) / 1000:.1f} km. FDIR is bound; watch /events.")
        state["done"][name] = {"seq": rec.get("seq"), "tick": rec.get("tick"), "summary": rec.get("summary")}
        save()
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="One-command orbit launch (#47). Dry run unless --go.")
    ap.add_argument("--assembly", required=True, help="launcher assembly id, e.g. asm-38246")
    ap.add_argument("--payload", default="0", help="0 or 10 (tonnes; picks the HITL-qualified ascent)")
    ap.add_argument("--kit", action="append", default=[], help="kit id to carry (optional, repeatable)")
    ap.add_argument("--fdir", default="", help=f"site-autonomy program (default {FDIR_FILE})")
    ap.add_argument("--fdir-sha", default="", help="assert the FDIR sha12 by hand if not in QUALIFIED_FDIR")
    ap.add_argument("--weather", choices=("dan", "issue47"), default="dan", help="dan = clear only (default)")
    ap.add_argument("--wait-weather", type=float, default=30.0, help="minutes to wait for a GO (default 30)")
    ap.add_argument("--go", action="store_true", help="LIVE: send the actions")
    ap.add_argument("--yes", action="store_true", help="skip the LAUNCH prompt (GitHub workflow)")
    args = ap.parse_args(argv)
    token = os.environ.get("SPACERACE_API_TOKEN", "")
    if args.go and not token:
        print("STOP: SPACERACE_API_TOKEN is not set.", file=sys.stderr)
        return 2
    url = os.environ.get("SPACERACE_API_URL") or DEFAULT_URL
    api = Api(url, token) if token else None
    try:
        return run(args, api, make_gate(url, token) if args.go else None)
    except Stop as exc:
        print(f"\nSTOP: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
