"""Launch driver against a fake ground segment. No network, no real missions."""

from __future__ import annotations

import asyncio

import pytest

from ground_segment.db import GroundStore
from ground_segment.org import autonomy
from ground_segment.org.driver import LaunchDriver
from ground_segment.org.store import OrgStore

HOME = "earth_pacific_sea_alpha"


class Resp:
    def __init__(self, status, body=None):
        self.status_code, self._body, self.text = status, body or {}, str(body)

    def json(self):
        return self._body


class FakeGS:
    """Minimal ground segment: preflight, create, read, approve."""

    def __init__(self, preflight_ok=True, create_status=200, raise_on_create=False):
        self.preflight_ok, self.create_status, self.raise_on_create = preflight_ok, create_status, raise_on_create
        self.calls, self.missions, self.approved = [], {}, []

    async def post(self, url, json=None, headers=None):
        path = url.split("//", 1)[-1].split("/", 1)[-1]
        self.calls.append(("POST", path, dict(headers or {})))
        if path == "missions/preflight":
            return Resp(200, {"checks_passed": self.preflight_ok, "problems": [] if self.preflight_ok else ["Existing work requires review"]})
        if path == "missions":
            if self.raise_on_create:
                raise TimeoutError("boom")
            if self.create_status == 200:
                self.missions[json["mission_id"]] = {"mission_id": json["mission_id"], "status": "RUNNING", "step_index": 0,
                                                     "phase": "ENQUEUE", "attempt": 0, "spec": json["spec"], "last_error": ""}
            return Resp(self.create_status, {"ok": self.create_status == 200, "detail": "refused"})
        if "/approve" in path:
            self.approved.append(path)
            return Resp(200, {"ok": True})
        return Resp(404)

    async def get(self, url, headers=None):
        mid = url.rsplit("/", 1)[-1]
        self.calls.append(("GET", mid, dict(headers or {})))
        return Resp(200, {"mission": self.missions[mid]}) if mid in self.missions else Resp(404)


def facts(fuel=519.9, cash=2_500_000, tick=4400):
    return {"tick": tick, "cash": cash, "fleet_value": 200000.0,
            "assemblies": [{"assembly_id": "asm-9", "label": "L", "node_id": HOME, "in_transit": False, "health": 1,
                            "fuel_t": fuel, "has_fault": False, "off_earth": False}],
            "flights": {"total": 2, "failed": 0}, "company_id": "co-36923"}


@pytest.fixture
def env(tmp_path):
    kv = GroundStore(db_path=str(tmp_path / "d.db"))
    org = OrgStore(kv)
    from ground_segment.org import strategist
    strategist.sync(org, kv, 4395)   # the app refreshes the strategist before every cycle; launches fail closed without it
    org.record_decision("vp_launch", "Fly the kit", "launch_payload", 241650.0, 9e5, {"verdict": "approve"},
                        ["vp_launch", "cfo"], {"vp_launch": "yes", "cfo": "yes"}, "approved", [], 4390, decision_id="launch:asm-9")
    return kv, org


def drv(env, gs, **kw):
    kv, org = env
    t = [0.0]
    d = LaunchDriver(org, kv, "https://gs.example", "ikey", "wkey", http=gs, clock=lambda: t[0], **kw)
    return d, t


def run(coro):
    return asyncio.run(coro)


def test_autonomy_off_creates_nothing(env):
    gs = FakeGS()
    d, _ = drv(env, gs)
    st = run(d.step(facts()))
    assert st["status"] == "waiting" and "autonomy is off" in st["detail"] and "payload on asm-9" in st["detail"]
    assert gs.calls == []


def test_payload_flow_preflight_create_then_approve_each_step_once(env):
    kv, _ = env
    autonomy.set_enabled(kv, True, "owner")
    gs = FakeGS()
    d, t = drv(env, gs)
    st = run(d.step(facts()))
    assert st["status"] == "sent" and st["mission_id"] == "org-payload-asm-9"
    assert [c[1] for c in gs.calls] == ["missions/preflight", "missions"]
    create_headers = gs.calls[1][2]
    assert create_headers["X-Swarm-Write-Key"] == "wkey" and "autonomous" in create_headers["X-Approver"]
    assert autonomy.state(kv)["spent_usd"] == pytest.approx(206550.0)
    run(d.step(facts()))
    run(d.step(facts()))            # same step again: must not approve twice
    assert gs.approved == ["missions/org-payload-asm-9/steps/0/approve?chain=false"]
    m = gs.missions["org-payload-asm-9"]
    m["step_index"] = [s["name"] for s in m["spec"]["steps"]].index("launch")
    run(d.step(facts()))
    assert gs.approved[-1].endswith("/approve?chain=true")
    m["status"] = "DONE"
    assert run(d.step(facts()))["status"] == "done"


def test_unfuelled_vehicle_runs_prep_without_launch(env):
    kv, _ = env
    autonomy.set_enabled(kv, True, "owner")
    gs = FakeGS()
    d, _ = drv(env, gs)
    st = run(d.step(facts(fuel=0.0)))
    assert st["stage"] == "prep" and st["mission_id"] == "org-prep-asm-9"
    kinds = [a["kind"] for s in gs.missions["org-prep-asm-9"]["spec"]["steps"] for a in s["actions"]]
    assert "launch_transit" not in kinds and "refuel_assembly" in kinds
    # one read-only probe first (does the ground segment accept the payload mission we send later?), then the create
    assert [c[1] for c in gs.calls] == ["missions/preflight", "missions"]


def test_reserve_and_budget_block_creation(env):
    kv, _ = env
    autonomy.set_enabled(kv, True, "owner")
    gs = FakeGS()
    d, _ = drv(env, gs)
    assert "reserve" in run(d.step(facts(cash=1_100_000)))["detail"] and gs.calls == []
    autonomy.set_budget(kv, 100_000, "owner")
    assert "budget" in run(d.step(facts()))["detail"] and gs.calls == []


def test_preflight_failure_does_not_create(env):
    kv, _ = env
    autonomy.set_enabled(kv, True, "owner")
    gs = FakeGS(preflight_ok=False)
    d, _ = drv(env, gs)
    st = run(d.step(facts()))
    assert st["status"] == "waiting" and "preflight" in st["detail"]
    assert [c[1] for c in gs.calls] == ["missions/preflight"] and autonomy.state(kv)["spent_usd"] == 0


def test_ambiguous_create_halts_and_blocked_mission_halts(env):
    kv, org = env
    autonomy.set_enabled(kv, True, "owner")
    d, _ = drv(env, FakeGS(raise_on_create=True))
    assert run(d.step(facts()))["status"] == "halted" and autonomy.state(kv)["halted"]
    autonomy.set_enabled(kv, True, "owner")
    kv.set_cache("org_launch_driver", {"status": "idle"})
    gs = FakeGS()
    d2, t = drv(env, gs)
    run(d2.step(facts()))
    gs.missions["org-payload-asm-9"]["status"] = "BLOCKED"
    assert run(d2.step(facts()))["status"] == "halted" and "BLOCKED" in autonomy.state(kv)["halted"]
    assert org.attention("vp_launch")


def test_no_decision_or_unconfigured(env):
    kv, org = env
    autonomy.set_enabled(kv, True, "owner")
    d = LaunchDriver(org, kv, "", "", "")
    assert run(d.step(facts()))["status"] == "blocked"
    d2, _ = drv(env, FakeGS())
    assert "no approved" in run(d2.step(facts(tick=9000)))["detail"]      # decision too old


def empty_fleet(cash=1_771_467.0, tick=4400, fresh=True):
    return {"tick": tick, "cash": cash, "fleet_value": 0.0, "assemblies": [], "flights": {"total": 5, "failed": 0},
            "company_id": "co-36923", "data": {"fresh": fresh}}


def test_empty_fleet_buys_exactly_one_launcher_then_waits(env):
    kv, org = env
    gs = FakeGS()
    d, t = drv(env, gs)
    autonomy.set_enabled(kv, True, "owner")
    st = run(d.step(empty_fleet(fresh=False)))                      # stale stream: never buy
    assert st["status"] == "idle" and "not fresh" in st["detail"] and not gs.missions
    st = run(d.step(empty_fleet()))
    assert st["status"] == "sent" and st["stage"] == "vehicle" and list(gs.missions) == ["org-launcher-1"]
    assert autonomy.state(kv)["spent_usd"] == pytest.approx(248861.0)
    spec = gs.missions["org-launcher-1"]["spec"]
    assert spec["steps"][0]["actions"][0]["blueprint_id"] == "bp_starter_lifter_mk1"
    gs.missions["org-launcher-1"]["status"] = "DONE"
    st = run(d.step(empty_fleet()))                                   # mission finished
    assert st["status"] == "done"
    t[0] += 60
    st = run(d.step(empty_fleet()))                                   # telemetry still shows no vehicle: do not buy again
    assert "launcher limit" in st["detail"] and list(gs.missions) == ["org-launcher-1"]
    assert autonomy.state(kv)["spent_usd"] == pytest.approx(248861.0)
    rows = {x["execution_id"]: x for x in __import__("ground_segment.org.execute", fromlist=["x"]).executions(org)}
    assert rows and all(x["decision_id"] == "launch:asm-9" for x in rows.values())


def test_launcher_is_not_bought_below_the_reserve(env):
    kv, org = env
    gs = FakeGS()
    d, _ = drv(env, gs)
    autonomy.set_enabled(kv, True, "owner")
    st = run(d.step(empty_fleet(cash=1_200_000.0)))                   # 1.2M - 248,861 < 1.0M reserve
    assert st["status"] == "waiting" and "reserve" in st["detail"] and not gs.missions


def test_no_launcher_is_bought_when_the_ground_segment_would_refuse_the_payload_mission(env):
    kv, org = env

    class OldTemplateGS(FakeGS):
        async def post(self, url, json=None, headers=None):
            if url.endswith("/missions/preflight"):
                self.calls.append(("POST", "missions/preflight", dict(headers or {})))
                assert json["mission_id"] == "org-template-probe" and json["spec"]["name"] == "orbit-payload"
                return Resp(200, {"checks_passed": False, "problems": [
                    "Mission differs from the reviewed power kit template. Check program bindings, receipts, evidence and weather."]})
            return await super().post(url, json=json, headers=headers)

    gs = OldTemplateGS()
    d, _ = drv(env, gs)
    autonomy.set_enabled(kv, True, "owner")
    st = run(d.step(empty_fleet()))
    assert st["status"] == "waiting" and "would not accept the payload mission" in st["detail"] and not gs.missions
    assert autonomy.state(kv)["spent_usd"] == 0.0


def test_probe_tolerates_only_the_problems_a_missing_vehicle_causes(env):
    kv, org = env

    class RealisticGS(FakeGS):
        async def post(self, url, json=None, headers=None):
            if url.endswith("/missions/preflight"):
                return Resp(200, {"checks_passed": False, "problems": [
                    "no ok receipt binding 'bm-fdir-ad14d67d30fd' to asm-org-probe as latest vehicle autonomy",
                    "asm-org-probe fuel outside the reviewed range", "Vehicle not healthy and idle at the home site"]})
            return await super().post(url, json=json, headers=headers)

    gs = RealisticGS()
    d, _ = drv(env, gs)
    autonomy.set_enabled(kv, True, "owner")
    st = run(d.step(empty_fleet()))
    assert st["status"] == "sent" and list(gs.missions) == ["org-launcher-1"]

