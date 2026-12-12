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

    def __init__(self, weather=None, fuel=0.0, launch_outcome="success", refuse=None, launch_weather=None):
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
            {"assembly_id": ASM, "node_id": "earth_pacific_sea_alpha", "in_transit": False, "health": 1.0, "fuel_t": self.fuel}]})

    # urllib opener for GETs
    def __call__(self, req, timeout=None):
        u = urllib.parse.urlparse(req.full_url)
        self.paths.append(u.path)
        if u.path == "/v1/company/whoami":
            if self.launch_weather and len(self.posts) >= 8:  # all pre-launch steps sent: weather for the launch gate
                wx = self.launch_weather.pop(0) if len(self.launch_weather) > 1 else self.launch_weather[0]
            else:
                wx = self.weather.pop(0) if len(self.weather) > 1 else self.weather[0]
            body = {"tick": self.tick, "cash_usd": 3_600_000.0, "stream_latest_seq": self.seq,
                    "home_spaceport": {"id": "earth_pacific_sea_alpha", "weather": wx}}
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
        self.tick += 1
        a = actions[0]
        k = a["kind"]
        if k in self.refuse:
            self._emit("action_receipt", {"ok": False, "summary": f"{k} refused: insufficient funds"})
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


def _args(tmp_path, **kw):
    f = tmp_path / "fdir.py"
    f.write_text(FDIR)
    a = dict(assembly=ASM, payload="0", kit=[], fdir=str(f), fdir_sha=sha12(FDIR), weather="dan", wait_weather=1.0,
             go=False, yes=True)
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


def test_hash_mismatch_and_missing_fdir_refuse_before_any_call(tmp_path):
    game = FakeGame()
    with pytest.raises(L.Stop, match="FDIR program sha12"):
        L.run(_args(tmp_path, go=True, fdir_sha="000000000000"), _api(game), game, out=lambda *_: None)
    with pytest.raises(L.Stop, match="FDIR program not found"):
        L.run(_args(tmp_path, go=True, fdir=str(tmp_path / "missing.py")), _api(game), game, out=lambda *_: None)
    with pytest.raises(L.Stop, match="not in QUALIFIED_FDIR"):
        L.run(_args(tmp_path, go=True, fdir_sha=""), _api(game), game, out=lambda *_: None)
    with pytest.raises(L.Stop, match="0 or 10"):
        L.run(_args(tmp_path, go=True, payload="5"), _api(game), game, out=lambda *_: None)
    assert game.posts == [] and game.paths == []


def test_refused_step_stops_and_resume_skips_done_steps(tmp_path):
    game = FakeGame(refuse={"upload_site_autonomy"})
    with pytest.raises(L.Stop, match="refused by the server"):
        L.run(_args(tmp_path, go=True), _api(game), game, out=lambda *_: None)
    assert [a[0]["kind"] for _, a in game.posts][-1] == "upload_site_autonomy"
    state = json.loads((L.STATE_DIR / f"launch-{ASM}.json").read_text())
    assert set(state["done"]) == {"buy_lox", "buy_lch4", "buy_lh2", "refuel"}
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
