import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ground_segment.db import GroundStore
from ground_segment.org import infra_ops as io
from ground_segment.org.infra_ops import Config, InfraExecutor
from ground_segment.org.store import OrgStore

REG = "reg.azurecr.io"
IMG = f"{REG}/bm/worker:v1"
TOKEN = "TOPSECRETTOKENVALUE123"
CFG = Config("sub", "rg", "env", REG)


class Resp:
    def __init__(self, code, body=None):
        self.status_code, self._b = code, body or {}

    def json(self):
        return self._b


class FakeHttp:
    def __init__(self, code=200, apps=()):
        self.code, self.apps, self.calls = code, list(apps), []

    async def _do(self, m, url, headers=None, json=None):
        self.calls.append((m, url, json))
        if self.code >= 400:
            return Resp(self.code, {"error": {"code": "Boom", "message": "x"}})
        if m == "get" and url.split("?")[0].endswith("/containerApps"):
            return Resp(200, {"value": [{"name": n} for n in self.apps]})
        if m == "get" and "managedEnvironments" in url:
            return Resp(200, {"id": "/envid", "location": "westus"})
        if m == "get":
            return Resp(200, {"properties": {"latestReadyRevisionName": "app--r1",
                                             "template": {"containers": [{"name": "c", "image": "old", "env": []}]}}})
        return Resp(200, {})

    async def get(self, url, headers=None, json=None):
        return await self._do("get", url, headers, json)

    async def post(self, url, headers=None, json=None):
        return await self._do("post", url, headers, json)

    async def patch(self, url, headers=None, json=None):
        return await self._do("patch", url, headers, json)

    async def put(self, url, headers=None, json=None):
        return await self._do("put", url, headers, json)

    async def delete(self, url, headers=None, json=None):
        return await self._do("delete", url, headers, json)


async def tok():
    return TOKEN


@pytest.fixture
def kv(tmp_path):
    return GroundStore(db_path=str(tmp_path / "i.db"))


@pytest.fixture
def org(kv):
    o = OrgStore(kv)
    io.init(o)
    return o


def mk(org, kv, http=None, cfg=CFG):
    return InfraExecutor(org, kv, cfg, http=http or FakeHttp(), token_provider=tok)


def run(c):
    return asyncio.run(c)


WORKER = {"op": "create_worker", "target": "bm-auto-a",
          "args": {"image": IMG, "command": ["python", "-m", "x"], "env": {"MODE": "fast"}}}
RESTART = {"op": "restart_app", "target": "web", "args": {}, "reason": "stuck"}


def test_defaults_off(kv):
    s = io.state(kv)
    assert s["enabled"] is False and s["used_ops"] == 0 and s["halted"] == "" and s["failures"] == 0
    assert Config("", "", "", "").configured() is False and CFG.configured()


def test_set_enabled_clears_halt(kv):
    io.halt(kv, "x")
    assert io.state(kv)["halted"] == "x"
    s = io.set_enabled(kv, True, "ann")
    assert s["enabled"] and s["halted"] == "" and s["failures"] == 0


def test_check_restart():
    assert io.check(RESTART, CFG) == ""
    assert io.check({"op": "restart_app", "target": "Bad Name", "args": {}}, CFG)
    assert io.check({"op": "restart_app", "target": "web", "args": []}, CFG)
    assert io.check({"op": "reboot", "target": "web", "args": {}}, CFG)


def test_check_scale():
    ok = {"op": "scale_app", "target": "web", "args": {"min_replicas": 0, "max_replicas": 2}}
    assert io.check(ok, CFG) == ""
    assert io.check({**ok, "args": {"min_replicas": 2, "max_replicas": 1}}, CFG)
    assert io.check({**ok, "args": {"min_replicas": 0, "max_replicas": 9}}, CFG)
    assert io.check({**ok, "target": "ground-segment"}, CFG)
    assert io.check({**ok, "target": "ground-segment", "args": {"min_replicas": 1, "max_replicas": 2}}, CFG) == ""


def test_check_deploy():
    ok = {"op": "deploy_image", "target": "web", "args": {"image": IMG}}
    assert io.check(ok, CFG) == ""
    assert io.check({**ok, "args": {"image": "evil.io/bm/worker:v1"}}, CFG)
    assert io.check({**ok, "args": {"image": f"{REG}/bm/worker"}}, CFG)
    assert io.check({**ok, "target": "ground-segment"}, CFG)


def test_check_create_worker():
    assert io.check(WORKER, CFG) == ""
    assert io.check({**WORKER, "target": "web"}, CFG)
    assert io.check({**WORKER, "args": {**WORKER["args"], "command": []}}, CFG)
    assert io.check({**WORKER, "args": {**WORKER["args"], "command": ["a b"]}}, CFG)
    for k, v in (("MODE", "sk-abc"), ("MODE", "my-Password"), ("API_TOKEN", "x"), ("MODE", "http://u:p@h/x"),
                 ("lower", "x"), ("MODE", "ghp_abc")):
        why = io.check({**WORKER, "args": {**WORKER["args"], "env": {k: v}}}, CFG)
        assert why and v not in why


def test_check_delete_worker():
    assert io.check({"op": "delete_worker", "target": "bm-auto-a", "args": {}}, CFG) == ""
    assert io.check({"op": "delete_worker", "target": "web", "args": {}}, CFG)
    assert io.check({"op": "delete_worker", "target": "ground-segment", "args": {}}, CFG)


def test_request_idempotent_and_refusals(org):
    a = io.request(org, "vp", RESTART, 100, CFG)
    b = io.request(org, "vp", RESTART, 101, CFG)
    assert a["status"] == "requested" and a["op_id"] == b["op_id"] and a["op_id"].startswith("io_")
    assert io.request(org, "vp", RESTART, 300, CFG)["op_id"] != a["op_id"]
    bad = {**WORKER, "args": {**WORKER["args"], "env": {"MODE": "sk-supersecret"}}}
    r = io.request(org, "vp", bad, 100, CFG)
    assert r["status"] == "refused" and "sk-supersecret" not in json.dumps(io.recent(org))
    assert len(io.recent(org)) == 3


def test_step_off_does_nothing(org, kv):
    io.request(org, "vp", RESTART, 1, CFG)
    http = FakeHttp()
    assert run(mk(org, kv, http).step(1)) == [] and http.calls == []
    rows = io.recent(org)
    assert rows[0]["status"] == "requested" and rows[0]["detail"]


def test_step_one_op_per_call(org, kv):
    io.set_enabled(kv, True, "b")
    io.request(org, "vp", RESTART, 1, CFG)
    io.request(org, "vp", {"op": "restart_app", "target": "api", "args": {}}, 1, CFG)
    http = FakeHttp()
    ex = mk(org, kv, http)
    out = run(ex.step(1))
    assert len(out) == 1 and out[0]["status"] == "done"
    assert [c[0] for c in http.calls] == ["get", "post"] and http.calls[1][1].endswith("/revisions/app--r1/restart?api-version=" + io.API_VERSION)
    assert sorted(r["status"] for r in io.recent(org)) == ["done", "requested"]
    run(ex.step(2))
    assert all(r["status"] == "done" for r in io.recent(org)) and io.state(kv)["used_ops"] == 2


def test_worker_cap(org, kv):
    io.set_enabled(kv, True, "b")
    io.request(org, "vp", WORKER, 1, CFG)
    http = FakeHttp(apps=["bm-auto-1", "bm-auto-2", "bm-auto-3", "web"])
    out = run(mk(org, kv, http).step(1))
    assert out[0]["status"] == "failed" and "cap" in out[0]["detail"]
    assert [c[0] for c in http.calls] == ["get"]


def test_create_worker_body(org, kv):
    io.set_enabled(kv, True, "b")
    io.request(org, "vp", WORKER, 1, CFG)
    http = FakeHttp()
    assert run(mk(org, kv, http).step(1))[0]["status"] == "done"
    method, url, body = http.calls[-1]
    assert method == "put" and body["location"] == "westus"
    p = body["properties"]
    assert "ingress" not in p["configuration"] and "secrets" not in p["configuration"]
    assert p["template"]["scale"] == {"minReplicas": 0, "maxReplicas": 1}
    assert p["template"]["containers"][0]["env"] == [{"name": "MODE", "value": "fast"}]


def test_three_failures_halt(org, kv):
    io.set_enabled(kv, True, "b")
    for i in range(4):
        io.request(org, "vp", {"op": "restart_app", "target": f"app{i}", "args": {}}, 1, CFG)
    http = FakeHttp(code=500)
    ex = mk(org, kv, http)
    for t in range(3):
        out = run(ex.step(t))
        assert out[0]["status"] == "failed" and out[0]["detail"] == "http 500 Boom"
    assert io.state(kv)["halted"]
    n = len(http.calls)
    assert run(ex.step(9)) == [] and len(http.calls) == n


def test_max_ops_enforced(org, kv):
    cfg = Config("sub", "rg", "env", REG, max_ops=1)
    io.set_enabled(kv, True, "b")
    io.request(org, "vp", RESTART, 1, cfg)
    io.request(org, "vp", {"op": "restart_app", "target": "api", "args": {}}, 1, cfg)
    ex = mk(org, kv, cfg=cfg)
    assert len(run(ex.step(1))) == 1
    assert run(ex.step(2)) == [] and io.state(kv)["used_ops"] == 1


def test_not_configured_does_nothing(org, kv):
    io.set_enabled(kv, True, "b")
    cfg = Config("", "", "", "")
    io.request(org, "vp", RESTART, 1, CFG)
    http = FakeHttp()
    assert run(mk(org, kv, http, cfg).step(1)) == [] and http.calls == []


def test_token_never_stored(org, kv):
    io.set_enabled(kv, True, "b")
    io.request(org, "vp", RESTART, 1, CFG)
    run(mk(org, kv).step(1))
    run(mk(org, kv, FakeHttp(code=403)).step(2))
    dump = json.dumps(org.db._fetchall("SELECT * FROM org_infra_ops", ()), default=str)
    assert TOKEN not in dump and TOKEN not in json.dumps(kv.get_cache(io.KEY), default=str)


def test_routes(org, kv):
    app = FastAPI()
    io.routes(app, org, kv, key="k")
    c = TestClient(app)
    assert c.post("/infra/autonomy", json={"enabled": True}).status_code == 403
    assert c.post("/infra/autonomy", json={"enabled": True}, headers={"X-Board-Key": "no"}).status_code == 403
    assert io.state(kv)["enabled"] is False
    assert c.post("/infra/autonomy", json={"enabled": True, "by": "a"}, headers={"X-Board-Key": "k"}).status_code == 200
    r = c.get("/infra/ops").json()
    assert r["state"]["enabled"] is True and r["ops"] == []


def test_from_env(monkeypatch):
    for k, v in (("SUBSCRIPTION", "s"), ("RESOURCE_GROUP", "r"), ("ENVIRONMENT", "e"), ("REGISTRY", "g"),
                 ("PROTECTED", "a, b"), ("MAX_WORKERS", "2")):
        monkeypatch.setenv("ORG_INFRA_" + k, v)
    c = Config.from_env()
    assert c.configured() and c.protected == ("a", "b") and c.max_workers == 2 and c.max_ops == 20
