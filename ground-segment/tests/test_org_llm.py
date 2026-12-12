"""Offline tests for org/llm.py: cache-friendly payloads, Brain accounting, review round. No network."""

from __future__ import annotations

import asyncio
import json

from ground_segment.db import GroundStore
from ground_segment.org import llm
from ground_segment.org.store import OrgStore

FACTS = {"tick": 4242, "ticks_left": 5838, "nev": 3_300_000, "rank": 2, "teams": 9, "orbit_achieved": True, "cash": 3_100_000}


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def ok(obj, usage=None, stop="end_turn"):
    return Resp(200, {"stop_reason": stop, "content": [{"type": "text", "text": json.dumps(obj)}],
                      "usage": usage or {"input_tokens": 100, "output_tokens": 50, "cache_creation_input_tokens": 0,
                                         "cache_read_input_tokens": 900}})


class FakeHttp:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    async def post(self, url, headers=None, json=None):
        self.calls.append({"url": url, "headers": headers, "json": json})
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


class FakeKv:
    def __init__(self):
        self.d = {}

    def get_cache(self, key):
        return {"data": self.d[key]} if key in self.d else None

    def set_cache(self, key, value):
        self.d[key] = value


def vpo(assessment="a", ask="b", spawn=None):
    return {"directive": "", "focus_org": "none", "budget_scale": "1.0", "assessment": assessment, "ask": ask, "spawn": spawn or []}


def ceoo(directive="d", focus="cfo", scale="1.0"):
    return {"directive": directive, "focus_org": focus, "budget_scale": scale, "assessment": "", "ask": "", "spawn": []}


def run(coro):
    return asyncio.run(coro)


def test_prefix_stable_and_shared():
    assert llm.shared_prefix() == llm.shared_prefix()
    assert len(llm.shared_prefix()) > 4000
    ctx = {"tick": 987654, "nev": 1234567}
    a = llm.build_payload("ceo", ctx, llm.CEO_SCHEMA)
    b = llm.build_payload("vp_launch", ctx, llm.VP_SCHEMA)
    assert a["system"][0]["text"].encode() == b["system"][0]["text"].encode()
    for p in (a, b):
        for block in p["system"]:
            assert "987654" not in block["text"] and "1234567" not in block["text"]
    assert a["output_config"] == b["output_config"]
    assert a["system"][1]["text"] != b["system"][1]["text"]
    assert llm.role_block("ceo") != llm.role_block("vp_launch")


def test_payload_shape_and_sorted_user_content():
    p = llm.build_payload("vp_orbital", {"b": 1, "a": {"y": 1, "x": 2}}, llm.VP_SCHEMA)
    assert len(p["system"]) == 2 and all(b["cache_control"] == {"type": "ephemeral"} for b in p["system"])
    assert p["model"] == "claude-fable-5-2" and p["max_tokens"] == 4096
    assert not {"temperature", "top_p", "thinking", "tool_choice"} & set(p)
    q = llm.build_payload("vp_orbital", {"a": {"x": 2, "y": 1}, "b": 1}, llm.VP_SCHEMA)
    assert p["messages"][0]["content"] == q["messages"][0]["content"] == '{"a":{"x":2,"y":1},"b":1}'


def test_cost_usd():
    usage = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_creation_input_tokens": 1_000_000,
             "cache_read_input_tokens": 1_000_000}
    assert abs(llm.cost_usd(usage) - 58.2) < 1e-9
    assert llm.cost_usd({}) == 0


def test_call_happy_path_and_failures():
    kv = FakeKv()
    http = FakeHttp(ok(vpo("fine", "none")))
    brain = llm.Brain("k", kv, http=http)
    assert run(brain.call("vp_launch", {"x": 1}, llm.VP_SCHEMA)) == vpo("fine", "none")
    s = brain.stats()
    assert s["calls"] == 1 and s["cache_read_tokens"] == 900 and s["cache_hit_ratio"] == 0.9 and s["cap_usd"] == 3.0
    assert kv.d["org_llm"]["calls"] == 1
    assert http.calls[0]["headers"]["x-api-key"] == "k"
    assert llm.Brain("k", FakeKv()).stats()["cache_hit_ratio"] == 0

    for resp, refusals in ((ok(vpo(), stop="refusal"), 1),
                           (ok(vpo(), stop="max_tokens"), 0),
                           (Resp(200, {"stop_reason": "end_turn", "content": [{"type": "text", "text": "nope"}], "usage": {}}), 0),
                           (ok({"assessment": "a"}), 0), (Resp(500, {}), 0)):
        b = llm.Brain("k", FakeKv(), http=FakeHttp(resp))
        assert run(b.call("vp_launch", {}, llm.VP_SCHEMA)) is None
        assert b.stats()["errors"] == 1 and b.stats()["refusals"] == refusals


def test_cap_and_due():
    brain = llm.Brain("k", FakeKv(), cap_usd=0.0001, http=FakeHttp(ok(vpo())))
    assert brain.enabled()
    run(brain.call("vp_launch", {}, llm.VP_SCHEMA))
    assert not brain.enabled()
    assert not llm.Brain("", FakeKv()).enabled()
    now = [0.0]
    b = llm.Brain("k", FakeKv(), review_seconds=240, http=FakeHttp(ok(ceoo())),
                  clock=lambda: now[0])
    assert b.due()
    run(b.review(_org_empty(), FACTS))
    assert not b.due()
    now[0] = 239
    assert not b.due()
    now[0] = 241
    assert b.due()


def _org_empty(tmp=None):
    import tempfile
    return OrgStore(GroundStore(db_path=tempfile.mkdtemp() + "/o.db"))


def test_review_ceo_first_then_vps_with_attention():
    org = _org_empty()
    org.raise_attention("k1", "vp_launch", "high", "flight_fail", "a flight failed", 4000)
    org.raise_attention("k2", "cfo", "low", "cash", "cash low", 4001)
    ceo = ok(ceoo("x" * 400, "vp_launch", "1.5"))
    vp = ok(vpo("risk " * 60, "help"))
    http = FakeHttp(ceo, vp, vp)
    kv = FakeKv()
    brain = llm.Brain("k", kv, http=http)
    out = run(brain.review(org, FACTS))
    assert out["calls"] == 3
    assert [c["json"]["system"][1]["text"].split(".")[0] for c in http.calls] == ["You are ceo", "You are vp_launch", "You are cfo"]
    assert len({c["json"]["system"][0]["text"] for c in http.calls}) == 1
    d = kv.d["org_ceo_directive"]
    assert len(d["directive"]) == 280 and d["focus_org"] == "vp_launch" and d["budget_scale"] == "1.5" and d["tick"] == 4242
    msgs = org.messages(recipient="ceo", types=("report",))
    assert {m["sender"] for m in msgs} == {"vp_launch", "cfo"}
    assert all(m["body"]["status"] == "amber" and len(m["body"]["top_risk"]) <= 160 for m in msgs)


def test_gateway_endpoint_is_configurable(monkeypatch):
    from ground_segment.org import llm

    assert llm.endpoint() == (llm.URL, {})
    monkeypatch.setenv("ORG_LLM_BASE_URL", "https://gateway.example/v1/messages")
    monkeypatch.setenv("ORG_LLM_EXTRA_HEADERS", '{"X-Gateway-Key": "k"}')
    assert llm.endpoint() == ("https://gateway.example/v1/messages", {"X-Gateway-Key": "k"})
    monkeypatch.setenv("ORG_LLM_EXTRA_HEADERS", "not json")
    assert llm.endpoint()[1] == {}


def test_unified_schema_and_cost_models():
    assert llm.CEO_SCHEMA is llm.VP_SCHEMA is llm.UNIFIED_SCHEMA
    assert "none" in llm.UNIFIED_SCHEMA["properties"]["focus_org"]["enum"]
    u = {"input_tokens": 1_000_000}
    assert abs(llm.cost_usd(u, "claude-haiku-5-5") - 0.10) < 1e-9
    assert abs(llm.cost_usd(u, "mystery") - 8.0) < 1e-9


def test_unified_schema_and_cost_models():
    assert llm.CEO_SCHEMA is llm.VP_SCHEMA is llm.UNIFIED_SCHEMA
    assert "none" in llm.UNIFIED_SCHEMA["properties"]["focus_org"]["enum"]
    u = {"input_tokens": 1_000_000}
    assert abs(llm.cost_usd(u, "claude-haiku-5-5") - 0.10) < 1e-9
    assert abs(llm.cost_usd(u, "mystery") - 8.0) < 1e-9
