"""One-command orbit launch for anyone with the repo and the team token (#47).

    python3 scripts/launch.py --assembly asm-38246 --payload 0          # dry run (default)
    python3 scripts/launch.py --assembly asm-38246 --payload 0 --go     # live, asks for LAUNCH

Remote writes require the shared recorder DATABASE_URL, token and interactive approval.
Talks to exactly three FREE endpoints, enforced by an allow-list:
  GET  /v1/company/whoami     weather gate, stream cursor, cash (polled <= every 10 s)
  GET  /v1/company/stream     receipts, telemetry_pulse, flight_playback (16-tick window)
and sends one batch per step (deterministic idempotency keys) through the
ActionGate seam (gate.DirectGate over client.SpaceRaceClient), the only code
allowed to POST actions (test_only_the_gate_posts_actions). It NEVER calls /v1/company/state or /v1/company/telemetry (metered).

The action bodies come from orbit_mission.first_orbit_mission (the same spec the
mission engine runs), so they are hash-checked and FDIR-guarded the same way.
Resume state: ~/.buttonsmissing/launch-<assembly>.json.

The manual writer must acquire the same PostgreSQL lease as the supervisor.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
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
HOME_SPACEPORT = "earth_pacific_sea_alpha"
MAX_TICK_AGE_S = 30.0
# Launch profile per home spaceport (whoami picks it). `qualified` = ascent sha12 -> payload t, HITL-qualified
# FROM THAT PAD (rotational assist differs by latitude). `shared_writer` = this is the team company, so writes
# need the team's PostgreSQL writer lease; another company's token has nothing to do with that lease.
SITES: dict[str, dict[str, Any]] = {
    HOME_SPACEPORT: {"destination": "leo_equatorial", "azimuth_deg": 87.5, "corridor": (0.0, 180.0),
                     "qualified": QUALIFIED_ASCENT, "shared_writer": True},
    # lat 39.66 N: lowest direct inclination is 39.66, so leo_return (51.64 deg) is the only LEO shell without a
    # plane change. 53.72 = astrokit.azimuth.launch_azimuth_deg(39.66, 51.64), ascending node.
    "earth_sardinia": {"destination": "leo_return", "azimuth_deg": 53.72, "corridor": (50.0, 165.0),
                       # 7ce7f324245b = ascent_starter_0t.py: flight stand from earth_sardinia az 53.72, 30 m/s shear,
                       # 0 t -> 247.9 x 277.2 km (2026-12-12, co-44287). 10 t is not stand-qualified from here.
                       "qualified": {"7ce7f324245b": 0.0}, "shared_writer": False},
}


class Stop(Exception):
    """A clean, explained stop. Nothing after this point was sent."""


class Api:
    def __init__(self, base_url: str, token: str, opener: Callable[..., Any] | None = None, sleep=time.sleep, clock=time.monotonic):
        self.base, self.token = base_url.rstrip("/"), token
        self.opener = opener or urllib.request.urlopen
        self.sleep, self.clock = sleep, clock
        self._last_whoami = float("-inf")
        self._tick: Any = object()
        self._tick_changed_at = clock()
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
        me = self._req("GET", "/v1/company/whoami")
        tick = me.get("tick")
        if tick != self._tick:
            self._tick, self._tick_changed_at = tick, self.clock()
        return me

    def tick_age_s(self) -> float:
        """Seconds since whoami's tick last advanced (stale world/weather if large)."""
        return self.clock() - self._tick_changed_at

    def stream(self, after_seq: int) -> list[dict[str, Any]]:
        return self._req("GET", "/v1/company/stream", {"after_seq": int(after_seq), "limit": 500}).get("packets") or []


def make_gate(base_url: str, token: str, shared_writer: bool = True):
    """The production ActionGate: DirectGate over the async SpaceRaceClient (needs httpx)."""
    from .client import SpaceRaceClient
    from .config import Settings
    from .gate import DirectGate

    settings = Settings(spacerace_api_url=base_url, spacerace_api_token=token, spacerace_site_gate="",
                        database_url="", db_path="", host="127.0.0.1", port=0, control_tick_seconds=1.0,
                        internal_api_key="", anthropic_api_key="", durable_api_key="")
    if urllib.parse.urlsplit(base_url).hostname in {"127.0.0.1","::1"}:
        return DirectGate(SpaceRaceClient(settings))
    from .config import load_settings
    from .writer import Writer
    if not shared_writer:
        # Another company: single writer per machine via Writer's file lock, not the team's PostgreSQL lease.
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        settings = dataclasses.replace(settings, db_path=str(STATE_DIR / "local"))
        client = SpaceRaceClient(settings)
        client.writer = Writer(settings)
        if not client.writer.acquire():
            raise Stop("Another launcher on this machine holds the local writer lock")
        return DirectGate(client)
    from .policy import unattended

    shared = load_settings()
    if not shared.is_postgres:
        raise Stop("Manual writer requires the shared PostgreSQL DATABASE_URL")
    class ManualGate(DirectGate):
        async def submit(self,idempotency_key,actions):
            lease = self.client.writer
            if not lease.acquire() or unattended():
                raise Stop("Another writer holds the lease or unattended mode is active")
            paused = lease.handle.execute("SELECT value_json FROM public.kv_cache WHERE cache_key='dispatch_stopped'").fetchone()
            if paused and json.loads(paused[0]):
                raise Stop("Dispatch stopped")
            return await super().submit(idempotency_key,actions)

    client = SpaceRaceClient(settings)
    client.writer = Writer(shared)
    return ManualGate(client)


class GateRunner:
    """Runs every gate.submit on ONE event loop (the async httpx client is bound to the loop that
    first used it; a fresh asyncio.run per step broke the second POST)."""

    def __init__(self, gate: Any):
        self.gate = gate
        self.loop = asyncio.new_event_loop()

    def submit(self, key: str, actions: list[dict[str, Any]]) -> dict[str, Any]:
        return self.loop.run_until_complete(self.gate.submit(key, actions)) or {}

    def close(self) -> None:
        client = getattr(self.gate, "client", None)
        if client is not None and hasattr(client, "aclose"):
            if getattr(client,"writer",None):
                client.writer.close()
            self.loop.run_until_complete(client.aclose())
        self.loop.close()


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


def spec_hash(step: dict[str, Any]) -> str:
    return sha12(json.dumps(step["actions"], sort_keys=True))


def done_key(step: dict[str, Any]) -> str:
    """Resume key = step name + exact action spec, so a changed program/amount is re-sent, not skipped."""
    return f"{step['name']}:{spec_hash(step)}"


def step_key(assembly_id: str, step: dict[str, Any], attempt: int = 0) -> str:
    """Deterministic per (assembly, step, exact actions, attempt). attempt only moves after an attributable refusal."""
    return wire.idempotency_key(f"bm-launch-{assembly_id}", f"{step['name']}-{spec_hash(step)}", attempt)


def receipt_markers(step: dict[str, Any]) -> list[str]:
    """Strings that must ALL appear in this step's receipt summary (live formats, ledger 2026-12-12)."""
    a = step["actions"][0]
    k = a["kind"]
    if k == "spot_trade":
        return [f"bought {a['delta_tonnes']:.2f}t {a['commodity']}"]
    if k == "refuel_assembly":
        return ["refueled", a["assembly_id"]]
    if k in ("upload_site_autonomy", "upload_flight_software"):
        return ["uploaded", f"'{a['name']}'"]
    if k in ("bind_site_autonomy", "bind_flight_software"):
        return ["bound", f"'{a['program_id']}'", a["assembly_id"]]
    if k == "launch_transit":
        return ["ORBIT ACHIEVED (flt-"]
    return [k]


def _attributable(step: dict[str, Any], summary: str, label: str = "") -> bool:
    """A refusal is ours only if it names this step's specifics (assembly/commodity/program)."""
    a = step["actions"][0]
    if a["kind"] == "spot_trade":
        # Commodity names are common ("refuel failed: insufficient lox"); a buy refusal must also carry its tonnage.
        t = float(a["delta_tonnes"])
        tonnage = {f"{t:.2f}t", f"{t:.2f} t", f"{t:.1f}t", f"{t:.1f} t", f"{t:g}t", f"{t:g} t"}
        return a["commodity"] in summary and any(x in summary for x in tonnage)
    ids = [str(a.get(f)) for f in ("assembly_id", "name", "program_id") if a.get(f)]
    return bool(ids) and any(i in summary for i in ids + ([label] if label else []))


def match_receipt(packets: list[dict[str, Any]], step: dict[str, Any], label: str = "") -> tuple[str, dict[str, Any]] | None:
    """('ok' | 'refused' | 'ambiguous', receipt) for the first receipt that bears on this step.

    ok        summary has every marker (launch: plus this assembly id/label, else wait for flight_playback)
    refused   ok=false and the summary names this step's assembly/commodity/program
    ambiguous ok=false that can't be attributed: never auto-retried
    """
    asm = step["actions"][0].get("assembly_id", "")
    for p in packets:
        if p.get("kind") != "action_receipt":
            continue
        d = p.get("data") or {}
        summary = str(d.get("summary") or "")
        rec = {"seq": p.get("seq"), "tick": p.get("tick"), **d}
        if d.get("ok"):
            if all(m in summary for m in receipt_markers(step)):
                if step["actions"][0]["kind"] != "launch_transit" or asm in summary or (label and label in summary):
                    return "ok", rec
                rec["needs_flight"] = True
                return "ok", rec
        else:
            return ("refused" if _attributable(step, summary, label) else "ambiguous"), rec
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
def load_programs(args: argparse.Namespace, out) -> tuple[float, Path, str, Path, str, str]:
    payload = float(args.payload)
    if payload not in ASCENT_FILES:
        raise Stop(f"--payload must be 0 or 10 (the HITL-qualified loads), got {args.payload}")
    asc_path = REPO / ASCENT_FILES[payload]
    ascent = asc_path.read_text(encoding="utf-8")
    fdir_path = Path(args.fdir) if args.fdir else REPO / FDIR_FILE
    if not fdir_path.exists():
        raise Stop(f"FDIR program not found at {fdir_path}. The next orbit must not fly without site autonomy (#45); "
                   "git pull, or pass --fdir PATH.")
    fdir = fdir_path.read_text(encoding="utf-8")
    actual = sha12(fdir)
    if actual in QUALIFIED_FDIR and (not args.fdir_sha or args.fdir_sha == actual):
        fdir_sha = actual
    elif args.fdir_sha and args.allow_unqualified_fdir:
        fdir_sha = args.fdir_sha   # first_orbit_mission still refuses if it doesn't match the file
        out("!" * 78)
        out(f"!! WARNING: flying a site-autonomy program that did NOT pass the autonomy stand ({actual}).")
        out("!! The last orbiter was lost to debris 4 minutes after orbit (#24). You asked for this explicitly.")
        out("!" * 78)
    elif args.fdir_sha:
        raise Stop(f"FDIR sha12 {actual} is not autonomy-stand qualified (QUALIFIED_FDIR). To fly it anyway pass BOTH "
                   "--fdir-sha and --allow-unqualified-fdir.")
    else:
        raise Stop(f"FDIR {fdir_path.name} (sha12 {actual}) is not in QUALIFIED_FDIR (autonomy-stand qualified, #45). "
                   "git pull for the qualified file, or pass --fdir-sha with --allow-unqualified-fdir.")
    return payload, asc_path, ascent, fdir_path, fdir, fdir_sha


def run(args: argparse.Namespace, api: Api | None, gate: Any = None, out=print, ask=input) -> int:
    payload, asc_path, ascent, fdir_path, fdir, fdir_sha = load_programs(args, out)
    weather = WEATHER_ISSUE_47 if args.weather == "issue47" else WEATHER_DAN
    me = api.whoami() if api is not None else {}
    home = me.get("home_spaceport_id") or HOME_SPACEPORT
    if home not in SITES:
        raise Stop(f"this token's home spaceport is {home}; no launch profile for it (known: {', '.join(SITES)}): "
                   "wrong team token?")
    site = SITES[home]
    try:
        spec = first_orbit_mission(ascent_source=ascent, fdir_source=fdir, fdir_sha12=fdir_sha,
                                   assembly_id=args.assembly, payload_t=payload, kits=args.kit or None, weather=weather,
                                   destination=site["destination"], azimuth_deg=site["azimuth_deg"],
                                   qualified=site["qualified"], corridor=site["corridor"])
    except MissionRefused as exc:
        raise Stop(f"refused at {home}: {exc}") from None
    if args.go and gate is None:
        gate = make_gate(api.base, api.token, site["shared_writer"])

    state_path = STATE_DIR / f"launch-{args.assembly}.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    state.setdefault("done", {})
    state.setdefault("attempts", {})

    def save() -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, indent=1))

    steps = spec["steps"]
    for name in args.retry_step or []:
        step = next((s for s in steps if s["name"] == name), None)
        if step is None:
            raise Stop(f"--retry-step {name}: no such step ({', '.join(s['name'] for s in steps)})")
        state["attempts"][done_key(step)] = state["attempts"].get(done_key(step), 0) + 1
        state["done"].pop(done_key(step), None)

    out("ButtonsMissing orbit launch")
    out(f"  vehicle   {args.assembly}   payload {payload:g} t   -> {steps[-1]['actions'][0]['destination_node']} "
        f"az {steps[-1]['actions'][0]['launch_azimuth_deg']}")
    out(f"  ascent    {asc_path.name} sha12 {spec['ascent_sha12']} (HITL-qualified for {site['qualified'][spec['ascent_sha12']]:g} t from {home})")
    out(f"  FDIR      {fdir_path.name} sha12 {fdir_sha}{' (autonomy stand: qualified)' if fdir_sha in QUALIFIED_FDIR else '  (NOT stand-qualified)'}")
    out(f"  weather   {'/'.join(weather.allowed)}, shear < {weather.max_shear_ms:g} m/s, lightning < {100 * weather.max_lightning:.0f}%, no override")

    if api is None:
        out("\nOFFLINE DRY RUN (no SPACERACE_API_TOKEN): planned batches, nothing sent:")
        for s in steps:
            out(f"  - {s['name']}: {json.dumps([{k: v for k, v in a.items() if k != 'source'} for a in s['actions']])}")
        return 0

    asm = latest_assembly(api, me, args.assembly)
    if asm is None:
        raise Stop(f"{args.assembly} is not in recent telemetry. Check the id (dashboard Fleet panel) and that it is on the pad.")
    if asm.get("node_id") != home or asm.get("in_transit") or (asm.get("health") or 0) < 0.9 or asm.get("has_fault"):
        raise Stop(f"{args.assembly} is not ready: node={asm.get('node_id')} in_transit={asm.get('in_transit')} "
                   f"health={asm.get('health')} fault={asm.get('has_fault')}")
    label = str(asm.get("label") or "")
    refuel = next(s for s in steps if s["name"] == "refuel")["actions"][0]
    need = sum(v for k, v in refuel.items() if k.endswith("_tonnes"))
    fuel = float(asm.get("fuel_t") or 0.0)
    buys = {s["name"] for s in steps if s["name"].startswith("buy_")}
    if fuel >= need - 0.5:
        skip = buys | {"refuel"}
        fuel_txt = f"already fueled ({fuel:.1f} t of {need:.1f} t): skipping purchase and refuel"
    elif fuel > 0.5 and not any(k.startswith("refuel:") for k in state["done"]):
        raise Stop(f"{args.assembly} is partly fueled ({fuel:.1f} t of {need:.1f} t) and per-propellant levels are not "
                   "visible from free endpoints. Top it up by hand or ask the team before launching.")
    elif args.skip_buy:
        skip = set(buys)
        fuel_txt = f"fuel {fuel:.1f} t -> --skip-buy: loading {need:.1f} t from node inventory (no purchase)"
    else:
        skip = set()
        fuel_txt = f"fuel {fuel:.1f} t -> will buy and load {need:.1f} t"
    ok, wx_txt = weather_ok(weather_of(me), weather)
    out(f"\nPre-flight checklist (tick {me.get('tick')}):")
    if me.get("home_spaceport_id"):
        out(f"  [x] home spaceport {me['home_spaceport_id']}")
    else:
        out(f"  [ ] home spaceport: whoami did not report one; assuming {HOME_SPACEPORT} (assembly node checked below)")
    out(f"  [x] {args.assembly} {label} at {asm.get('node_id')}, idle, health {100 * float(asm.get('health') or 0):.0f}%")
    out(f"  [x] {fuel_txt}")
    out(f"  [x] cash ${float(me.get('cash_usd') or 0):,.0f}")
    out(f"  [{'x' if ok else ' '}] weather now: {wx_txt}")
    done_txt = ", ".join(k.split(":")[0] for k in state["done"] if any(done_key(s) == k for s in steps)) or "none"
    out(f"  steps already done (resume file {state_path}): {done_txt}")

    if not args.go:
        out("\nDRY RUN: nothing sent. Planned batches:")
        for s in steps:
            tag = "skip" if s["name"] in skip or done_key(s) in state["done"] else "send"
            out(f"  [{tag}] {s['name']}: key {step_key(args.assembly, s, state['attempts'].get(done_key(s), 0))}")
        out("Re-run with --go to launch.")
        return 0

    if not args.yes and ask("\nType LAUNCH to proceed: ").strip() != "LAUNCH":
        raise Stop("not confirmed; nothing sent")

    runner = gate if isinstance(gate, GateRunner) else GateRunner(gate)
    try:
        for s in steps:
            _do_step(s, args, api, runner, state, save, skip, weather, label, out)
    finally:
        if runner is not gate:
            runner.close()
    return 0


def _do_step(s, args, api, runner, state, save, skip, weather, label, out) -> None:
    name, dk = s["name"], done_key(s)
    if name in skip or dk in state["done"]:
        out(f"- {name}: skipped ({'not needed' if name in skip else 'done earlier'})")
        return
    if name == "launch":
        out("- launch: waiting for weather ...")
        deadline = api.clock() + 60 * args.wait_weather
        while True:
            me = api.whoami()
            ok, wx_txt = weather_ok(weather_of(me), weather)
            if ok and api.tick_age_s() > MAX_TICK_AGE_S:
                ok, wx_txt = False, f"HOLD: weather data is stale (server tick {me.get('tick')} unchanged for {api.tick_age_s():.0f} s)"
            if ok:
                break
            if api.clock() >= deadline:
                raise Stop(f"weather never cleared within {args.wait_weather:g} min ({wx_txt}). Re-run later; done steps are kept.")
            out(f"  {wx_txt}")
        out(f"  {wx_txt}")
    else:
        me = api.whoami()
    baseline = int(me.get("stream_latest_seq") or 0)
    key = step_key(args.assembly, s, state["attempts"].get(dk, 0))
    try:
        resp = runner.submit(key, s["actions"])
    except Exception as exc:
        raise Stop(f"{name}: sending failed ({type(exc).__name__}: {exc}). The batch MAY have been queued. Check /events; "
                   "re-running the same command is safe (same key, the server won't double-execute).") from None

    if resp.get("deduplicated"):
        # The same key ran before (e.g. a re-run without the resume file): no new receipt will come.
        hit = match_receipt(api.stream(max(0, baseline - 400)), s, label)
        if not hit or hit[0] != "ok":
            raise Stop(f"{name} already ran in an earlier attempt (server deduplicated it) and its successful receipt is "
                       "not in the 16-tick stream window, so success can't be proven. Check /events; if it really "
                       f"failed, re-run with --retry-step {name}.")
        verdict, rec = hit
    else:
        verdict, rec = wait_for(api, baseline, lambda pk: match_receipt(pk, s, label), RECEIPT_TIMEOUT_S, f"receipt for {name}")
    if verdict == "refused":
        state["attempts"][dk] = state["attempts"].get(dk, 0) + 1
        save()
        raise Stop(f"{name} was refused by the server: {rec.get('summary')}. Nothing executed. Fix the cause and re-run; "
                   "this step will use a new key, done steps are skipped.")
    if verdict == "ambiguous":
        raise Stop(f"a refusal appeared right after {name} that doesn't name this step: '{rec.get('summary')}'. It may "
                   f"be another writer's. Check /events. If it was {name}, re-run with --retry-step {name}; otherwise "
                   "re-run as is (same key, the server won't double-execute).")
    out(f"- {name}: ok  {rec.get('summary', '')[:110]}{'  (deduplicated)' if resp.get('deduplicated') else ''}")
    if name == "launch":
        flight = wait_for(api, baseline, lambda pk: find_flight(pk, args.assembly), FLIGHT_TIMEOUT_S,
                          f"flight_playback for {args.assembly}")
        state["done"][dk] = {"seq": rec.get("seq"), "flight": flight.get("id"), "outcome": flight.get("outcome")}
        save()
        if str(flight.get("outcome")).lower() != "success":
            raise Stop(f"flight {flight.get('id')} ended '{flight.get('outcome')}': {flight.get('diagnostic')}")
        out(f"\nORBIT: {flight.get('id')} {float(flight.get('achieved_periapsis_m') or 0) / 1000:.1f} x "
            f"{float(flight.get('achieved_apoapsis_m') or 0) / 1000:.1f} km. FDIR is bound; watch /events.")
        return
    state["done"][dk] = {"seq": rec.get("seq"), "tick": rec.get("tick"), "summary": rec.get("summary")}
    save()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="One-command orbit launch (#47). Dry run unless --go.")
    ap.add_argument("--assembly", required=True, help="launcher assembly id, e.g. asm-38246")
    ap.add_argument("--payload", default="0", help="0 or 10 (tonnes; picks the HITL-qualified ascent)")
    ap.add_argument("--kit", action="append", default=[], help="kit id to carry (optional, repeatable)")
    ap.add_argument("--fdir", default="", help=f"site-autonomy program (default {FDIR_FILE})")
    ap.add_argument("--fdir-sha", default="", help="sha12 of a NON-qualified FDIR (needs --allow-unqualified-fdir)")
    ap.add_argument("--allow-unqualified-fdir", action="store_true", help="fly an FDIR that did not pass the stand")
    ap.add_argument("--skip-buy", action="store_true", help="propellant is already at the node: refuel without buying")
    ap.add_argument("--retry-step", action="append", default=[], help="deliberately retry a step under a new key")
    ap.add_argument("--weather", choices=("dan", "issue47"), default="dan", help="dan = clear only (default)")
    ap.add_argument("--wait-weather", type=float, default=30.0, help="minutes to wait for a GO (default 30)")
    ap.add_argument("--go", action="store_true", help="LIVE: send the actions")
    ap.add_argument("--yes", action="store_true", help="deprecated, refused with --go")
    args = ap.parse_args(argv)
    token = os.environ.get("SPACERACE_API_TOKEN", "")
    if args.go and args.yes:
        print("Remote launch requires interactive confirmation", file=sys.stderr)
        return 2
    if args.go and not token:
        print("STOP: SPACERACE_API_TOKEN is not set.", file=sys.stderr)
        return 2
    url = os.environ.get("SPACERACE_API_URL") or DEFAULT_URL
    api = Api(url, token) if token else None
    try:
        return run(args, api)
    except Stop as exc:
        print(f"\nSTOP: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
