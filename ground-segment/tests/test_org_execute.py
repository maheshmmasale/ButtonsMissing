import asyncio

import pytest

from ground_segment.db import GroundStore
from ground_segment.org import execute
from ground_segment.org.execute import Executor, mission_id, to_mission, why_not
from ground_segment.org.store import OrgStore

BUILD = {"kind": "build_assembly", "blueprint_id": "bp_x", "node_id": "earth_pacific_sea_alpha"}
TRADE = {"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 5.0}
LAUNCH = {"kind": "launch_transit", "assembly_id": "asm-1", "launch_azimuth_deg": 87.5}


class Resp:
    def __init__(self, code, body=None):
        self.status_code, self._b, self.text = code, body or {}, str(body or "")

    def json(self):
        return self._b


class FakeHttp:
    def __init__(self, code=200, exc=None):
        self.code, self.exc, self.calls = code, exc, []

    async def post(self, url, json=None, headers=None):
        self.calls.append((url, json, headers))
        if self.exc:
            raise self.exc
        return Resp(self.code, {"detail": "x" * 500} if self.code >= 400 else {"ok": True})


@pytest.fixture
def org(tmp_path):
    return OrgStore(GroundStore(db_path=str(tmp_path / "e.db")))


def decide(org, did="dec-1", actions=(BUILD,), cost=1000.0, status="approved", verdict="approve", **memo):
    org.record_decision("vp_launch", "t", "launch", cost, 1.0, {"verdict": verdict, **memo}, ["cfo"], {}, status,
                        list(actions), 10, decision_id=did)


def ex(org, http, mode="auto", **kw):
    return Executor(org, mode, kw.pop("base_url", "http://gs"), kw.pop("key", "k"), http=http, **kw)


def run(c):
    return asyncio.run(c)


def test_to_mission_happy_path():
    m = to_mission({"decision_id": "Dec_ABC.1", "actions": [BUILD, TRADE]})
    assert m["mission_id"] == "org-dec-abc-1"
    steps = m["spec"]["steps"]
    assert [s["name"] for s in steps] == ["0-build_assembly", "1-spot_trade"]
    assert steps[0]["receipt"] == {"contains": ["bp_x"]} and steps[0]["actions"] == [BUILD]
    assert why_not({"decision_id": "d", "actions": [BUILD]}) == ""


def test_mission_id_deterministic_and_bounded():
    assert mission_id("A" * 100) == mission_id("A" * 100) and len(mission_id("A" * 100)) <= 48
    assert mission_id("dec-x") == "org-dec-x"


@pytest.mark.parametrize("actions,frag", [
    ([], "no actions"),
    ([{**BUILD, "node_id": "<node>"}], "placeholder"),
    ([{"kind": "build_assembly", "blueprint_id": "bp"}], "missing"),
    ([{**BUILD, "bogus": 1}], "unknown field"),
    ([{"kind": "submit_rfp_bid", "rfp_id": "r"}], "unknown kind"),
    ([LAUNCH], "FDIR"),
])
def test_to_mission_none(actions, frag):
    d = {"decision_id": "d1", "actions": actions}
    assert to_mission(d) is None and frag in why_not(d)


def test_shadow_never_calls_http(org):
    decide(org)
    http = FakeHttp()
    e = ex(org, http, "shadow")
    out = run(e.step(11))
    assert out[0]["status"] == "shadowed" and http.calls == []
    assert execute.get(org, "org-dec-1")["detail"] == "would send 1 actions"
    run(e.step(12))
    assert http.calls == []


def test_approve_mode_waits_then_sends_once(org):
    decide(org)
    http = FakeHttp()
    e = ex(org, http, "approve")
    run(e.step(11))
    run(e.step(12))
    assert http.calls == [] and execute.get(org, "org-dec-1")["status"] == "awaiting_board"
    r = run(e.approve("dec-1", "alice"))
    assert r["ok"] and len(http.calls) == 1
    url, body, headers = http.calls[0]
    assert url == "http://gs/missions" and headers == {"X-Internal-Key": "k"} and body["mission_id"] == "org-dec-1"
    assert run(e.approve("dec-1", "alice"))["ok"] is False
    run(e.step(13))
    assert len(http.calls) == 1


def test_shadowed_then_approve_mode_queues(org):
    decide(org)
    run(ex(org, FakeHttp(), "shadow").step(1))
    http = FakeHttp()
    run(ex(org, http, "approve").step(2))
    assert execute.get(org, "org-dec-1")["status"] == "awaiting_board" and http.calls == []


def test_auto_sends_cheap_queues_launch_and_big(org):
    decide(org, "cheap")
    decide(org, "big", cost=30000.0)
    http = FakeHttp()
    e = ex(org, http, "auto", auto_max_usd=25000.0)
    run(e.step(11))
    assert execute.get(org, "org-cheap")["status"] == "sent"
    assert execute.get(org, "org-big")["status"] == "awaiting_board"
    assert len(http.calls) == 1


def test_auto_launch_gating(org):
    fdir = [{"kind": "upload_site_autonomy", "name": "f", "source": "x=1"},
            {"kind": "bind_site_autonomy", "assembly_id": "asm-1", "program_id": "f"},
            {**LAUNCH, "weather_override": False}]
    decide(org, "l1", actions=fdir)
    http = FakeHttp()
    run(ex(org, http, "auto").step(1))
    assert execute.get(org, "org-l1")["status"] == "awaiting_board" and http.calls == []
    http2 = FakeHttp()
    run(ex(org, http2, "auto", auto_launch=True).step(2))   # still queued: row already handled
    assert http2.calls == []
    run(ex(org, http2, "auto", auto_launch=True).approve("l1", "bob"))
    assert len(http2.calls) == 1


def test_auto_launch_true_sends_fresh(org):
    fdir = [{"kind": "upload_site_autonomy", "name": "f", "source": "x=1"},
            {"kind": "bind_site_autonomy", "assembly_id": "asm-1", "program_id": "f"},
            {**LAUNCH, "weather_override": False}]
    decide(org, "l2", actions=fdir)
    http = FakeHttp()
    run(ex(org, http, "auto", auto_launch=True).step(1))
    assert len(http.calls) == 1


def test_refused_not_resent(org):
    decide(org)
    http = FakeHttp(422)
    e = ex(org, http)
    run(e.step(1))
    row = execute.get(org, "org-dec-1")
    assert row["status"] == "refused" and row["http_status"] == 422 and len(row["detail"]) <= 300
    run(e.step(2))
    assert len(http.calls) == 1
    assert run(e.approve("dec-1", "x"))["ok"] is False


def test_transport_error_failed_then_manual_retry(org):
    decide(org)
    http = FakeHttp(exc=ConnectionError("down"))
    e = ex(org, http)
    run(e.step(1))
    assert execute.get(org, "org-dec-1")["status"] == "failed"
    run(e.step(2))
    assert len(http.calls) == 1
    http.exc = None
    assert run(e.approve("dec-1", "x"))["ok"] and len(http.calls) == 2
    assert execute.get(org, "org-dec-1")["status"] == "sent"


def test_500_is_failed(org):
    decide(org)
    run(ex(org, FakeHttp(500)).step(1))
    assert execute.get(org, "org-dec-1")["status"] == "failed"


def test_rejected_and_vetoed_never_execute(org):
    decide(org, "r", status="rejected")
    decide(org, "v", status="vetoed")
    decide(org, "n", verdict="reject")
    decide(org, "o", status="approved_override", verdict="reject", ceo_override=True)
    http = FakeHttp()
    e = ex(org, http)
    run(e.step(1))
    assert [x["execution_id"] for x in execute.executions(org)] == ["org-o"]
    assert not e.eligible(org.decisions(status="rejected")[0])[0]
    assert not e.eligible(org.decisions(status="vetoed")[0])[0]
    assert run(e.approve("r", "x"))["ok"] is False


def test_blocked_without_config(org):
    decide(org)
    http = FakeHttp()
    run(ex(org, http, base_url="").step(1))
    row = execute.get(org, "org-dec-1")
    assert row["status"] == "blocked" and row["detail"] == "no ground segment configured" and http.calls == []
    http2 = FakeHttp()
    run(ex(org, http2, key="").step(1))
    assert http2.calls == []


def test_unknown_mode_falls_back_to_shadow(org, monkeypatch):
    monkeypatch.setenv("ORG_EXECUTE_MODE", "yolo")
    assert Executor.from_env(org).mode == "shadow"
    assert ex(org, FakeHttp(), "bogus").mode == "shadow"


def test_idempotent_mission_ids(org):
    decide(org)
    http = FakeHttp()
    e = ex(org, http)
    run(e.step(1))
    decide(org)   # re-recorded decision
    run(e.step(2))
    assert len(http.calls) == 1 and len(execute.executions(org)) == 1


def test_portal_renders_execution_queue(org):
    from ground_segment.org.portal import render_html
    page = render_html({"mode": "shadow", "loop": {"execute_mode": "approve", "executions": [
        {"execution_id": "org-x", "decision_id": "x\"><b>", "status": "awaiting_board", "detail": "<i>", "tick": 3}]}})
    assert "EXECUTION: approve" in page and "Execution queue" in page and "Approve</button>" in page
    assert "<i>" not in page and "x\"><b>" not in page
