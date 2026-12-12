"""Offline tests for org/workers.py and the VP spawn flow. Fake http only, no network."""

from __future__ import annotations

import asyncio
import json

from ground_segment.org import llm, workers

from test_org_llm import FACTS, FakeKv, Resp, _org_empty, ceoo, vpo

USAGE = {"input_tokens": 1000, "output_tokens": 100, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0}
WORKER_OUT = {"result": "found it", "confidence": "high", "next_step": "do x"}


def run(coro):
    return asyncio.run(coro)


class ModelHttp:
    """Canned responses by request model; records every request."""

    def __init__(self, vp_spawn=None, worker_ok=True):
        self.vp_spawn, self.worker_ok, self.calls = vp_spawn or [], worker_ok, []

    async def post(self, url, headers=None, json=None):
        import json as j
        self.calls.append(json)
        if json["model"] == llm.WORKER_MODEL:
            if not self.worker_ok:
                return Resp(500, {})
            obj = WORKER_OUT
        elif json["system"][1]["text"].startswith("You are ceo"):
            obj = ceoo()
        else:
            obj = vpo(spawn=self.vp_spawn)
        return Resp(200, {"stop_reason": "end_turn", "content": [{"type": "text", "text": j.dumps(obj)}], "usage": USAGE})


FULL = dict(FACTS, assemblies=[{"assembly_id": "A1", "off_earth": False}])


def spawns(n):
    return [{"role": "analyst", "task": f"task {i}"} for i in range(n)]


def test_lifecycle_and_counts():
    org = _org_empty()
    w = workers.spawn(org, "cfo", "analyst", "t", 10, "m")
    assert workers.counts(org) == {"running": 1, "closed": 0, "failed": 0}
    workers.close(org, w, 11, "res", "nxt", 0.01)
    w2 = workers.spawn(org, "cfo", "auditor", "t2", 12, "m")
    workers.close(org, w2, 13, "", "", 0.0, status="failed")
    assert workers.counts(org) == {"running": 0, "closed": 1, "failed": 1}
    assert workers.results_for(org, "cfo") == [{"role": "analyst", "task": "t", "result": "res", "next_step": "nxt"}]
    assert len(workers.recent(org)) == 2 and workers.recent(org)[0]["worker_id"] == w2


def test_run_closes_or_fails():
    org = _org_empty()
    b = llm.Brain("k", FakeKv(), http=ModelHttp())
    out = run(workers.run(b, org, "cfo", "analyst", "look", FULL))
    assert out["status"] == "closed" and workers.counts(org)["closed"] == 1
    assert workers.recent(org)[0]["result"] == "found it" and workers.recent(org)[0]["cost_usd"] > 0
    b2 = llm.Brain("k", FakeKv(), http=ModelHttp(worker_ok=False))
    assert run(workers.run(b2, org, "cfo", "analyst", "look", FULL))["status"] == "failed"
    assert workers.counts(org) == {"running": 0, "closed": 1, "failed": 1}


def test_worker_cost_uses_haiku_rates_and_stats():
    org = _org_empty()
    b = llm.Brain("k", FakeKv(), http=ModelHttp())
    run(workers.run(b, org, "cfo", "analyst", "look", FULL))
    expected = (1000 * 0.10 + 100 * 0.50) / 1_000_000
    assert abs(b.totals["usd"] - expected) < 1e-12 and abs(b.totals["worker_usd"] - expected) < 1e-12
    assert b.stats()["worker_calls"] == 1


def test_worker_context_is_need_to_know():
    org = _org_empty()
    http = ModelHttp()
    run(workers.run(llm.Brain("k", FakeKv(), http=http), org, "vp_markets", "analyst", "look", FULL))
    req = http.calls[0]
    ctx = json.loads(req["messages"][0]["content"])
    assert set(ctx) == {"task", "view", "company_rules"} and "assemblies" not in ctx["view"]
    assert req["model"] == llm.WORKER_MODEL and req["output_config"]["format"]["schema"] == llm.WORKER_SCHEMA
    assert req["system"][1]["text"] == llm.worker_block("analyst")
    assert req["system"][0]["text"] == llm.shared_prefix()


def _review(http, org=None, cap=3.0):
    org = org or _org_empty()
    org.raise_attention("k1", "vp_launch", "high", "flight_fail", "x", 4000)
    org.raise_attention("k2", "cfo", "low", "cash", "y", 4001)
    org.raise_attention("k3", "vp_orbital", "low", "z", "z", 4002)
    b = llm.Brain("k", FakeKv(), cap_usd=cap, http=http)
    return org, b, run(b.review(org, FULL))


def test_vp_spawn_capped_at_two_and_four_per_round():
    from ground_segment.org import llm as _llm
    _llm.MAX_WORKERS_PER_VP, _llm.MAX_WORKERS_PER_ROUND = 2, 4   # small caps for this test; production allows 10 per VP
    http = ModelHttp(vp_spawn=spawns(3))
    org, b, out = _review(http)
    # 3 VPs each ask for 3 (schema maxItems ignored by the fake): 2 + 2, then the round cap of 4 stops the third
    assert out["workers"] == 4 and workers.counts(org)["closed"] == 4
    assert sum(1 for c in http.calls if c["model"] == llm.WORKER_MODEL) == 4
    per_vp = [len(workers.results_for(org, v, limit=10)) for v in ("vp_launch", "vp_orbital", "cfo")]
    assert sorted(per_vp) == [0, 2, 2]


def test_results_feed_next_review_and_cap_blocks_workers():
    http = ModelHttp(vp_spawn=spawns(1))
    org, b, _ = _review(http)
    n = len(http.calls)
    run(b.review(org, FULL))
    launch = [c for c in http.calls[n:] if c["model"] != llm.WORKER_MODEL and c["system"][1]["text"].startswith("You are vp_launch")]
    ctx = json.loads(launch[0]["messages"][0]["content"])
    assert ctx["worker_results"] and ctx["worker_results"][0]["result"] == "found it"
    http2 = ModelHttp(vp_spawn=spawns(2))
    org2, _, out = _review(http2, cap=0.0)
    assert out["workers"] == 0 and not http2.calls
