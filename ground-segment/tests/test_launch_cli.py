"""#47: one-command launcher against a fake game server (whoami / stream / gate). No live calls."""

from __future__ import annotations

import argparse
import io
import json
import urllib.parse
from pathlib import Path

import pytest

from ground_segment import launch as L
from ground_segment.orbit_mission import sha12

FDIR = "def step_site(telem, mem):\n    return {'duty_cycle': 0.3, 'evade_conjunction': True}\n"
ASM = "asm-38246"


class FakeGame:
    """Free endpoints + a gate. Executes actions on the next 'tick' and emits receipts like the live server."""

    home, report_home = "earth_pacific_sea_alpha", False   # report_home: whoami carries home_spaceport_id

    def __init__(self, weather=None, fuel=0.0, launch_outcome="success", refuse=None, launch_weather=None, frozen=False):
        self.frozen = frozen
        self.foreign_refusal: set[str] = set()   # kinds after which ANOTHER writer's refusal arrives instead of ours
        self.foreign_refusal_summary = "post_market_order refused: limit price out of band"
        self.foreign_launch = False              # someone else's orbit receipt + flight, ours never comes
        self.launch_weather = list(launch_weather or [])
        self.seq, self.tick, self.packets, self.posts = 100, 2000, [], []
        self.weather = list(weather or [{"clearance": "clear", "wind_shear_ms": 7.0, "lightning_risk": 0.0}])
        self.fuel, self.launch_outcome, self.refuse = fuel, launch_outcome, refuse or set()
        self.paths = []
        self._pulse()

    def _emit(self, kind, data):
        self.seq += 1
        self.packets.append({"seq": self.seq, "tick": self.tick, "kind": kind, "data": data})

    def _pulse(self):
        self._emit("telemetry_pulse", {"tick": self.tick, "assemblies": [
            {"assembly_id": ASM, "node_id": self.home, "in_transit": False, "health": 1.0, "fuel_t": self.fuel}]})

    # urllib opener for GETs
    def __call__(self, req, timeout=None):
        u = urllib.parse.urlparse(req.full_url)
        self.paths.append(u.path)
        if u.path == "/v1/company/whoami":
            if not self.frozen:
                self.tick += 4  # ~10 s of 2.5 s ticks between polls
            if self.launch_weather and len(self.posts) >= 8:  # all pre-launch steps sent: weather for the launch gate
                wx = self.launch_weather.pop(0) if len(self.launch_weather) > 1 else self.launch_weather[0]
            else:
                wx = self.weather.pop(0) if len(self.weather) > 1 else self.weather[0]
            body = {"tick": self.tick, "cash_usd": 3_600_000.0, "stream_latest_seq": self.seq,
                    "home_spaceport": {"id": self.home, "weather": wx},
                    **({"home_spaceport_id": self.home} if self.report_home else {})}
        elif u.path == "/v1/company/stream":
            after = int(urllib.parse.parse_qs(u.query)["after_seq"][0])
            body = {"packets": [p for p in self.packets if p["seq"] > after]}
        else:
            raise AssertionError(f"unexpected path {u.path}")
        return io.BytesIO(json.dumps(body).encode())

    # ActionGate
    async def submit(self, key, actions):
        if key in {k for k, _ in self.posts}:
            return {"queued": 0, "deduplicated": True}
        self.posts.append((key, actions))
        if not self.frozen:
            self.tick += 1
        a = actions[0]
        k = a["kind"]
        if k in self.foreign_refusal:
            self._emit("action_receipt", {"ok": False, "summary": self.foreign_refusal_summary})
            return {"queued": 1}
        if k == "launch_transit" and self.foreign_launch:
            self._emit("action_receipt", {"ok": True, "summary": "ORBIT ACHIEVED (flt-9): Orbit achieved for asm-other"})
            self._emit("flight_playback", {"id": "flt-9", "assembly_id": "asm-other", "phase": "ascent", "outcome": "success"})
            return {"queued": 1}
        if k in self.refuse:
            who = a.get("assembly_id") or a.get("name") or a.get("commodity")
            amount = f" {a['delta_tonnes']:.2f}t" if k == "spot_trade" else ""
            self._emit("action_receipt", {"ok": False, "summary": f"{k}{amount} refused for {who}: insufficient funds"})
            return {"queued": 1}
        if k == "spot_trade":
            s = f"bought {a['delta_tonnes']:.2f}t {a['commodity']} at earth_pacific_sea_alpha for $1 ($1/t)"
        elif k == "refuel_assembly":
            self.fuel = sum(v for f, v in a.items() if f.endswith("_tonnes"))
            s = f"refueled {a['assembly_id']} at earth_pacific_sea_alpha: onboard now {self.fuel:.2f}t total"
        elif k == "upload_site_autonomy":
            s = f"compiled & uploaded Edge Site Autonomy '{a['name']}' (edge-1)"
        elif k == "bind_site_autonomy":
            s = f"bound Edge Site Autonomy '{a['program_id']}' (edge-1) to {a['assembly_id']} (0-lag local control active)"
        elif k == "upload_flight_software":
            s = f"compiled & uploaded Ascent flight software '{a['name']}' (gnc-1)"
        elif k == "bind_flight_software":
            s = f"bound Ascent GNC '{a['program_id']}' (gnc-1) to {a['assembly_id']}"
        elif k == "launch_transit":
            s = "ORBIT ACHIEVED (flt-1): Orbit achieved at T+513.5s: 266.8 x 282.5 km"
        self._emit("action_receipt", {"ok": True, "summary": s, "created_id": None})
        if k == "launch_transit":
            self._emit("flight_playback", {"id": "flt-1", "assembly_id": a["assembly_id"], "phase": "ascent",
                                           "outcome": self.launch_outcome, "diagnostic": "test",
                                           "achieved_apoapsis_m": 282_500.0, "achieved_periapsis_m": 266_800.0})
        self._pulse()
        return {"queued": 1, "deduplicated": False}


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


@pytest.fixture(autouse=True)
def _state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(L, "STATE_DIR", tmp_path / "state")
    # Replay f94bf93 exactly. Production scripts change independently of qualification.
    monkeypatch.setattr(L,"ASCENT_FILES",{n: str(Path(__file__).parent/"data"/f"qualified_{n}t.txt") for n in (0,10)})


def _args(tmp_path, **kw):
    f = tmp_path / "fdir.py"
    f.write_text(FDIR)
    a = dict(assembly=ASM, payload="0", kit=[], fdir=str(f), fdir_sha=sha12(FDIR), weather="dan", wait_weather=1.0,
             go=False, yes=True, allow_unqualified_fdir=True, skip_buy=False, retry_step=[])
    a.update(kw)
    return argparse.Namespace(**a)


def _api(game):
    c = Clock()
    return L.Api("https://sim.example", "sr-test", opener=game, sleep=c.sleep, clock=c)


def test_dry_run_sends_nothing(tmp_path):
    game, out = FakeGame(), []
    assert L.run(_args(tmp_path), _api(game), game, out=out.append) == 0
    assert game.posts == [] and "DRY RUN" in "\n".join(out)
    assert set(game.paths) <= {"/v1/company/whoami", "/v1/company/stream"}
    assert L.run(_args(tmp_path), None, None, out=out.append) == 0  # offline: no token


def test_live_happy_path_in_order_with_deterministic_keys(tmp_path):
    game, out = FakeGame(), []
    assert L.run(_args(tmp_path, go=True), _api(game), game, out=out.append) == 0
    kinds = [a[0]["kind"] for _, a in game.posts]
    assert kinds == ["spot_trade"] * 3 + ["refuel_assembly", "upload_site_autonomy", "bind_site_autonomy",
                                          "upload_flight_software", "bind_flight_software", "launch_transit"]
    assert "ORBIT: flt-1 266.8 x 282.5 km" in "\n".join(out)
    keys = [k for k, _ in game.posts]
    game2 = FakeGame()
    L.STATE_DIR = tmp_path / "state2"
    L.run(_args(tmp_path, go=True), _api(game2), game2, out=lambda *_: None)
    assert [k for k, _ in game2.posts] == keys
    assert "/v1/company/state" not in game.paths and "/v1/company/telemetry" not in game.paths


def test_weather_hold_then_go_and_hold_timeout(tmp_path):
    scrub = {"clearance": "scrub", "wind_shear_ms": 50.0, "lightning_risk": 0.7}
    gusty = {"clearance": "clear", "wind_shear_ms": 35.0, "lightning_risk": 0.0}
    clear = {"clearance": "clear", "wind_shear_ms": 7.0, "lightning_risk": 0.0}
    game, out = FakeGame(launch_weather=[scrub, gusty, clear]), []
    assert L.run(_args(tmp_path, go=True), _api(game), game, out=out.append) == 0
    text = "\n".join(out)
    assert "HOLD: weather is scrub" in text and "HOLD: shear too high" in text
    game = FakeGame(launch_weather=[scrub])
    L.STATE_DIR = tmp_path / "s3"
    with pytest.raises(L.Stop, match="weather never cleared"):
        L.run(_args(tmp_path, go=True), _api(game), game, out=lambda *_: None)
    assert game.posts[-1][1][0]["kind"] == "bind_flight_software"  # launch never sent


def test_hash_mismatch_and_missing_fdir_refuse_before_any_post(tmp_path):
    game = FakeGame()
    with pytest.raises(L.Stop, match="FDIR program sha12"):
        L.run(_args(tmp_path, go=True, fdir_sha="000000000000"), _api(game), game, out=lambda *_: None)
    with pytest.raises(L.Stop, match="FDIR program not found"):
        L.run(_args(tmp_path, go=True, fdir=str(tmp_path / "missing.py")), _api(game), game, out=lambda *_: None)
    with pytest.raises(L.Stop, match="not in QUALIFIED_FDIR"):
        L.run(_args(tmp_path, go=True, fdir_sha=""), _api(game), game, out=lambda *_: None)
    with pytest.raises(L.Stop, match="0 or 10"):
        L.run(_args(tmp_path, go=True, payload="5"), _api(game), game, out=lambda *_: None)
    assert game.posts == [] and set(game.paths) <= {"/v1/company/whoami"}   # whoami (free) picks the site first


class Sardinia(FakeGame):
    home, report_home = "earth_sardinia", True


def test_site_profile_comes_from_whoami(tmp_path, monkeypatch):
    from astrokit.azimuth import launch_azimuth_deg
    from ground_segment.gate import DirectGate

    sard = L.SITES["earth_sardinia"]
    assert abs(sard["azimuth_deg"] - launch_azimuth_deg(39.66, 51.64)) < 0.01
    assert sard["corridor"][0] <= sard["azimuth_deg"] <= sard["corridor"][1]
    # an ascent qualified from the Pacific pad is NOT qualified from Sardinia
    with pytest.raises(L.Stop, match="refused at earth_sardinia: .*not HITL-qualified"):
        L.run(_args(tmp_path, go=True), _api(Sardinia()), None, out=lambda *_: None)
    asc = sha12(Path(L.ASCENT_FILES[0]).read_text(encoding="utf-8"))
    monkeypatch.setitem(L.SITES, "earth_sardinia", {**sard, "qualified": {asc: 0.0}})
    game = Sardinia()
    assert L.run(_args(tmp_path, go=True), _api(game), game, out=lambda *_: None) == 0
    launch = game.posts[-1][1][0]
    assert (launch["destination_node"], launch["launch_azimuth_deg"]) == ("leo_return", 53.72)
    # another company's token never needs the team's PostgreSQL writer lease; the team's still does
    monkeypatch.delenv("DATABASE_URL", raising=False)
    local = L.make_gate("https://sim.example", "sr-x", shared_writer=False)
    assert type(local) is DirectGate and local.client.writer.valid()   # client refuses remote posts without a writer
    with pytest.raises(L.Stop, match="local writer lock"):
        L.make_gate("https://sim.example", "sr-x", shared_writer=False)
    local.client.writer.close()
    with pytest.raises(L.Stop, match="PostgreSQL"):
        L.make_gate("https://sim.example", "sr-x")
    game = Sardinia()
    game.home = "earth_kourou"
    with pytest.raises(L.Stop, match="no launch profile"):
        L.run(_args(tmp_path), _api(game), game, out=lambda *_: None)
    assert game.posts == []


def test_refused_step_stops_and_resume_skips_done_steps(tmp_path):
    game = FakeGame(refuse={"upload_site_autonomy"})
    with pytest.raises(L.Stop, match="refused by the server"):
        L.run(_args(tmp_path, go=True), _api(game), game, out=lambda *_: None)
    assert [a[0]["kind"] for _, a in game.posts][-1] == "upload_site_autonomy"
    state = json.loads((L.STATE_DIR / f"launch-{ASM}.json").read_text())
    assert {k.split(":")[0] for k in state["done"]} == {"buy_lox", "buy_lch4", "buy_lh2", "refuel"}
    game.refuse.clear()
    before = len(game.posts)
    out = []
    assert L.run(_args(tmp_path, go=True), _api(game), game, out=out.append) == 0
    resent = [a[0]["kind"] for _, a in game.posts[before:]]
    assert resent[0] == "upload_site_autonomy" and "spot_trade" not in resent and "refuel_assembly" not in resent


def test_already_fueled_skips_purchase(tmp_path):
    game = FakeGame(fuel=520.0)
    assert L.run(_args(tmp_path, go=True), _api(game), game, out=lambda *_: None) == 0
    assert [a[0]["kind"] for _, a in game.posts][0] == "upload_site_autonomy"


def test_failed_flight_is_reported(tmp_path):
    game = FakeGame(launch_outcome="fuel_exhausted")
    with pytest.raises(L.Stop, match="ended 'fuel_exhausted'"):
        L.run(_args(tmp_path, go=True), _api(game), game, out=lambda *_: None)


def test_metered_paths_are_blocked():
    api = L.Api("https://sim.example", "t", opener=lambda *a, **k: (_ for _ in ()).throw(AssertionError("sent")))
    for path in ("/v1/company/telemetry", "/v1/company/state", "/v1/company/actions"):
        with pytest.raises(L.Stop, match="allow-list"):
            api._req("GET", path)


def test_rerun_without_resume_file_uses_dedup_receipts(tmp_path):
    game = FakeGame(launch_weather=[{"clearance": "scrub", "wind_shear_ms": 9.0, "lightning_risk": 0.0}])
    with pytest.raises(L.Stop, match="weather never cleared"):
        L.run(_args(tmp_path, go=True), _api(game), game, out=lambda *_: None)
    for f in L.STATE_DIR.glob("*.json"):
        f.unlink()  # e.g. a fresh GitHub runner without the cache
    game.launch_weather = [{"clearance": "clear", "wind_shear_ms": 7.0, "lightning_risk": 0.0}]
    n = len(game.posts)
    out = []
    assert L.run(_args(tmp_path, go=True), _api(game), game, out=out.append) == 0
    assert "(deduplicated)" in "\n".join(out) and [a[0]["kind"] for _, a in game.posts[n:]] == ["launch_transit"]


def test_default_path_uses_the_qualified_repo_fdir_and_refuses_a_bad_bind(tmp_path):
    from ground_segment.orbit_mission import QUALIFIED_FDIR

    repo_fdir = L.REPO / L.FDIR_FILE
    assert set(QUALIFIED_FDIR) == {"ad14d67d30fd"}
    assert sha12(repo_fdir.read_text()) == "ad14d67d30fd"
    game, out = FakeGame(), []
    assert L.run(_args(tmp_path, go=True, fdir="", fdir_sha=""), _api(game), game, out=out.append) == 0
    bind = next(a[0] for _, a in game.posts if a[0]["kind"] == "bind_site_autonomy")
    assert bind == {"kind": "bind_site_autonomy", "assembly_id": ASM, "program_id": "bm-fdir-ad14d67d30fd"}
    assert "NOT stand-qualified" not in "\n".join(out)
    kinds = [a[0]["kind"] for _, a in game.posts]
    assert kinds.index("bind_site_autonomy") < kinds.index("launch_transit")
    L.STATE_DIR = tmp_path / "s-bind"
    game = FakeGame(refuse={"bind_site_autonomy"})
    with pytest.raises(L.Stop, match="bind_fdir was refused"):
        L.run(_args(tmp_path, go=True, fdir="", fdir_sha=""), _api(game), game, out=lambda *_: None)
    assert "launch_transit" not in [a[0]["kind"] for _, a in game.posts]


def test_unattributable_refusal_stops_without_bumping_the_key(tmp_path):
    game = FakeGame()
    game.foreign_refusal = {"upload_site_autonomy"}
    with pytest.raises(L.Stop, match="doesn't name this step"):
        L.run(_args(tmp_path, go=True), _api(game), game, out=lambda *_: None)
    state = json.loads((L.STATE_DIR / f"launch-{ASM}.json").read_text())
    assert state["attempts"] == {}  # never auto-retried under a new key
    assert "upload_fdir" not in {k.split(":")[0] for k in state["done"]}


def test_someone_elses_orbit_is_not_ours(tmp_path):
    game = FakeGame()
    game.foreign_launch = True
    L.FLIGHT_TIMEOUT_S, saved = 30.0, L.FLIGHT_TIMEOUT_S
    try:
        with pytest.raises(L.Stop, match=f"no flight_playback for {ASM}"):
            L.run(_args(tmp_path, go=True), _api(game), game, out=lambda *_: None)
    finally:
        L.FLIGHT_TIMEOUT_S = saved
    step = {"name": "launch", "actions": [{"kind": "launch_transit", "assembly_id": ASM}]}
    pk = [{"seq": 1, "kind": "action_receipt", "data": {"ok": True, "summary": "flt-2 something else"}}]
    assert L.match_receipt(pk, step) is None  # "flt-" alone is not a launch receipt


def test_changed_fdir_is_uploaded_again_not_skipped(tmp_path):
    game = FakeGame()
    assert L.run(_args(tmp_path, go=True), _api(game), game, out=lambda *_: None) == 0
    f2 = tmp_path / "fdir2.py"
    f2.write_text(FDIR + "# v2\n")
    n = len(game.posts)
    L.run(_args(tmp_path, go=True, fdir=str(f2), fdir_sha=sha12(f2.read_text())), _api(game), game, out=lambda *_: None)
    resent = [a[0]["kind"] for _, a in game.posts[n:]]
    assert resent[:2] == ["upload_site_autonomy", "bind_site_autonomy"] and "spot_trade" not in resent


def test_unqualified_fdir_needs_the_extra_flag(tmp_path):
    game = FakeGame()
    with pytest.raises(L.Stop, match="allow-unqualified-fdir"):
        L.run(_args(tmp_path, go=True, allow_unqualified_fdir=False), _api(game), game, out=lambda *_: None)
    out = []
    L.run(_args(tmp_path), _api(game), game, out=out.append)
    assert "WARNING: flying a site-autonomy program that did NOT pass" in "\n".join(out)


def test_stale_weather_holds(tmp_path):
    game = FakeGame(frozen=True)
    with pytest.raises(L.Stop, match="stale"):
        L.run(_args(tmp_path, go=True), _api(game), game, out=lambda *_: None)
    assert "launch_transit" not in [a[0]["kind"] for _, a in game.posts]


def test_live_end_to_end_over_real_keepalive_http(tmp_path, monkeypatch):
    """All 9 steps through the PRODUCTION gate (DirectGate + httpx AsyncClient) against a local HTTP/1.1 server."""
    import asyncio
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    game = FakeGame()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # keep-alive: the client reuses its connection across POSTs

        def _send(self, body):
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            class R:
                full_url = "http://x" + self.path
            self._send(json.loads(game(R()).read()))

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path.startswith("/v1/company/actions")
            self._send(asyncio.run(game.submit(body["idempotency_key"], body["actions"])))

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setattr(L, "WHOAMI_MIN_INTERVAL_S", 0.0)
    monkeypatch.setattr(L, "STREAM_POLL_S", 0.01)
    try:
        out = []
        assert L.run(_args(tmp_path, go=True), L.Api(url, "sr-test"), L.make_gate(url, "sr-test"), out=out.append) == 0
    finally:
        srv.shutdown()
    assert len(game.posts) == 9 and game.posts[-1][1][0]["kind"] == "launch_transit"
    assert "ORBIT: flt-1" in "\n".join(out)


def test_buy_refusal_needs_commodity_and_tonnage_to_be_ours(tmp_path):
    step = {"name": "buy_lox", "actions": [{"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 414.0}]}
    other = [{"seq": 1, "kind": "action_receipt", "data": {"ok": False, "summary": "refuel failed: insufficient lox"}}]
    ours = [{"seq": 2, "kind": "action_receipt", "data": {"ok": False, "summary": "spot_trade 414.00t lox refused: insufficient cash"}}]
    assert L.match_receipt(other, step)[0] == "ambiguous"
    assert L.match_receipt(ours, step)[0] == "refused"
    game = FakeGame()
    game.foreign_refusal = {"spot_trade"}
    game.foreign_refusal_summary = "refuel failed: insufficient lox"
    with pytest.raises(L.Stop, match="doesn't name this step"):
        L.run(_args(tmp_path, go=True), _api(game), game, out=lambda *_: None)
    state_file = L.STATE_DIR / f"launch-{ASM}.json"
    assert not state_file.exists() or json.loads(state_file.read_text())["attempts"] == {}  # no key bump -> no re-buy


def test_send_failure_says_it_may_have_been_queued(tmp_path):
    class Boom(FakeGame):
        async def submit(self, key, actions):
            raise RuntimeError("connection reset")
    game = Boom()
    with pytest.raises(L.Stop, match="MAY have been queued"):
        L.run(_args(tmp_path, go=True), _api(game), game, out=lambda *_: None)
