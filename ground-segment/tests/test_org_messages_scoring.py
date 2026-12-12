import pytest

from ground_segment.db import GroundStore
from ground_segment.org import messages, scoring
from ground_segment.org.messages import MessageError
from ground_segment.org.store import OrgStore

GOAL = {"objective": "Reach orbit again", "kpi": "launch_success_rate"}
SOURCES = {k: "sim_sweep" for k in ("p_success", "value_success", "value_loss", "cost_usd")}


@pytest.fixture
def org(tmp_path):
    return OrgStore(GroundStore(db_path=str(tmp_path / "o.db")))


def prop(**kw):
    p = {"id": "p1", "proposer": "vp_launch", "title": "Launch 2", "kind": "launch", "cost_usd": 10_000, "p_success": 0.9,
         "value_success": 100_000, "value_loss": 20_000, "earnings_per_tick": 0, "ticks_to_revenue": 0, "new_business": False,
         "affected": [], "actions": [{"type": "launch", "vehicle": "v1"}], "sources": dict(SOURCES)}
    return {**p, **kw}


# ---- messages ----
def test_goal_down_and_report_up_only(org):
    assert messages.send(org, "goal", "ceo", "vp_launch", 100, GOAL).startswith("msg-")
    for sender, recipient in (("vp_markets", "vp_launch"), ("vp_launch", "ceo")):  # sideways, up
        with pytest.raises(MessageError):
            messages.send(org, "goal", sender, recipient, 100, GOAL)
    with pytest.raises(MessageError):
        messages.send(org, "goal", "ceo", "vp_launch", 100, {"objective": "no kpi"})
    report = {"status": "amber", "kpis": {"launch_success_rate": 0.5}, "top_risk": "one RUD", "ask": "budget"}
    messages.send(org, "report", "vp_launch", "ceo", 100, report)
    for sender, recipient in (("ceo", "vp_launch"), ("vp_launch", "cfo")):  # down, sideways
        with pytest.raises(MessageError):
            messages.send(org, "report", sender, recipient, 100, report)
    with pytest.raises(MessageError):  # no raw data in a report
        messages.send(org, "report", "vp_launch", "ceo", 100, {"status": "red", "telemetry": [1, 2, 3]})
    assert [m["type"] for m in org.messages()] == ["report", "goal"]  # rejected messages are never stored


def test_envelope_rules(org):
    alert = {"severity": "high", "summary": "data gap"}
    messages.send(org, "alert", "pulse", "vp_infra", 100, alert)
    bad = [("chat", "ceo", "cfo", alert), ("alert", "nobody", "cfo", alert), ("alert", "ceo", "nobody", alert),
           ("goal", "pulse", "ceo", GOAL), ("alert", "ceo", "cfo", ["severity", "summary"]), ("alert", "ceo", "cfo", {"severity": "high"}),
           ("alert", "ceo", "cfo", {**alert, "summary": "x" * messages.MAX_BODY_BYTES}),
           ("alert", "ceo", "cfo", {**alert, "summary": "key sr-AbC123xyz789"}), ("alert", "ceo", "cfo", {**alert, "note": "sk-ant-api03-zzz"}),
           ("alert", "ceo", "cfo", {**alert, "password": "hunter2"}), ("alert", "ceo", "cfo", {**alert, "summary": "the API_KEY is set"})]
    for type_, sender, recipient, body in bad:
        with pytest.raises(MessageError):
            messages.send(org, type_, sender, recipient, 100, body)
    assert len(org.messages()) == 1


def test_inbox_is_scoped_and_drops_expired(org):
    messages.send(org, "alert", "vp_infra", "vp_launch", 100, {"severity": "high", "summary": "lag"}, ttl_ticks=10)
    messages.send(org, "goal", "ceo", "vp_launch", 100, GOAL)
    messages.send(org, "goal", "ceo", "cfo", 100, GOAL)
    assert {m["type"] for m in messages.inbox(org, "vp_launch", 105)} == {"alert", "goal"}
    assert [m["type"] for m in messages.inbox(org, "vp_launch", 110)] == ["goal"]  # alert expired at tick 110
    assert [m["type"] for m in messages.inbox(org, "vp_launch", 105, types=("alert",))] == ["alert"]
    assert messages.inbox(org, "vp_launch", 500) == [] and messages.inbox(org, "vp_markets", 105) == []
    with pytest.raises(MessageError):
        messages.inbox(org, "", 105)


def test_request_service_filters_output(org):
    seen = []

    def quote(args):
        seen.append(args)
        return {"feasible": True, "p_success": 0.93, "cost_usd": 180_000, "earliest_tick": 400, "trace": [1, 2, 3], "program": "src"}

    args = {"payload_t": 2.0, "node": "LEO", "by_tick": 900}
    out = messages.request_service(org, {("vp_launch", "delivery_quote"): quote}, "vp_markets", "vp_launch", "delivery_quote", args, 100)
    assert out == {"feasible": True, "p_success": 0.93, "cost_usd": 180_000, "earliest_tick": 400} and seen == [args]
    request, response = messages.inbox(org, "vp_launch", 100)[0], messages.inbox(org, "vp_markets", 100)[0]
    assert request["body"] == {"interface": "delivery_quote", "args": args}
    assert response["type"] == "service_response" and response["body"]["result"] == out and response["refs"] == [request["msg_id"]]
    assert messages.request_service(org, {}, "vp_launch", "vp_infra", "data_status", {}, 100) == {}  # no handler


def test_request_service_rejects_bad_calls(org):
    args = {"payload_t": 2.0, "node": "LEO", "by_tick": 900}
    calls = [("vp_launch", "delivery_quote", {"payload_t": 2.0}), ("vp_launch", "delivery_quote", {**args, "extra": 1}),
             ("vp_launch", "price_quote", args), ("vp_ventures", "delivery_quote", args), ("nobody", "delivery_quote", args)]
    for provider, interface, a in calls:
        with pytest.raises(MessageError):
            messages.request_service(org, {}, "vp_markets", provider, interface, a, 100)
    with pytest.raises(MessageError):  # a provider cannot leak fields outside the interface
        messages.send(org, "service_response", "vp_launch", "vp_markets", 100,
                      {"interface": "delivery_quote", "result": {"feasible": True, "trace": "raw"}})
    assert org.messages() == []


# ---- scoring ----
def test_delta_nev_arithmetic_and_validation():
    assert scoring.delta_nev(0.9, 100_000, 20_000, 10_000) == {
        "p_success": 0.9, "value_success": 100_000, "value_loss": 20_000, "cost_usd": 10_000, "expected_earnings": 0, "delta_nev": 78_000}
    out = scoring.delta_nev(0.9, 100_000, 20_000, 10_000, earnings_per_tick=10, ticks_left=1000, ticks_to_revenue=100)
    assert out["expected_earnings"] == 8_100 and out["delta_nev"] == 86_100
    assert scoring.delta_nev(0.5, 0, 0, 0, 10, ticks_left=50, ticks_to_revenue=80)["expected_earnings"] == 0  # too late to earn
    assert scoring.delta_nev(1 / 3, 100, 0, 0)["delta_nev"] == 33.33
    for bad in ((1.2, 1, 1, 1), (-0.1, 1, 1, 1), (0.5, -1, 1, 1), (0.5, 1, float("nan"), 1), (0.5, 1, 1, float("inf")), (0.5, 1, 1, None)):
        with pytest.raises(ValueError):
            scoring.delta_nev(*bad)
    with pytest.raises(ValueError):
        scoring.delta_nev(0.5, 1, 1, 1, ticks_to_revenue=-5)


def test_score_proposal_verdicts():
    memo = scoring.score_proposal(prop(), 2_000_000, 500)
    assert memo["verdict"] == "approve" and memo["delta_nev"] == 78_000 and memo["reserve_after"] == 1_990_000
    assert memo["ticks_left"] == 500 and memo["sources"] == SOURCES and memo["missing_sources"] == []
    assert scoring.score_proposal(prop(), None, 500)["verdict"] == "approve"
    assert scoring.score_proposal(prop(p_success=0.05), 2_000_000, 500)["verdict"] == "reject"
    assert scoring.score_proposal(prop(), 1_005_000, 500)["verdict"] == "veto_reserve"
    assert scoring.score_proposal(prop(cost_usd=5_000), 1_005_000, 500)["verdict"] == "approve"  # exactly at the floor
    guess = scoring.score_proposal(prop(sources={"cost_usd": "catalog", "value_success": "rfp-12"}), 2_000_000, 500)
    assert guess["verdict"] == "needs_evidence" and guess["missing_sources"] == ["p_success", "value_loss"]
    earning = scoring.score_proposal(prop(p_success=0.05, earnings_per_tick=100, ticks_to_revenue=100), 2_000_000, 1100)
    assert earning["expected_earnings"] == 5_000 and earning["verdict"] == "reject"


def run(org, votes=None, cash=2_000_000, **kw):
    p = prop(**kw)
    return scoring.decide(org, p, scoring.score_proposal(p, cash, 500), votes, 100)


def test_decide_tiers(org):
    small = run(org)
    assert small["approvers"] == ["vp_launch"] and small["status"] == "approved" and small["votes"] == {"vp_launch": "yes"}
    assert org.messages() == []  # the owner needs no memo from itself
    mid = run(org, id="p2", cost_usd=100_000, value_success=400_000)
    assert mid["approvers"] == ["vp_launch", "cfo"] and mid["status"] == "approved" and mid["votes"] == {"vp_launch": "yes", "cfo": "yes"}
    new = run(org, id="p3", proposer="vp_ventures", cost_usd=5_000, new_business=True, affected=["vp_markets"])
    assert new["approvers"] == ["ceo", "cfo", "vp_ventures", "vp_markets"] and new["status"] == "approved"
    big = run(org, id="p4", cost_usd=400_000, value_success=2_000_000, cash=5_000_000)
    assert big["approvers"] == ["ceo", "cfo", "vp_launch"]
    assert run(org, {"vp_markets": "no"}, id="p5", proposer="vp_ventures", new_business=True, affected=["vp_markets"])["status"] == "rejected"
    assert run(org, id="p6", p_success=0.05)["status"] == "rejected"  # owner alone may not approve a failing memo
    assert run(org, {"vp_launch": "yes"}, id="p7", sources={})["status"] == "rejected"  # nor one without evidence
    with pytest.raises(ValueError):
        run(org, {"vp_launch": "maybe"}, id="p8")


def test_cfo_veto_and_ceo_override(org):
    veto = run(org, {"vp_launch": "yes"}, cost_usd=100_000, value_success=400_000, cash=1_050_000)
    assert veto["memo"]["verdict"] == "veto_reserve" and veto["status"] == "vetoed" and veto["votes"] == {"vp_launch": "yes", "cfo": "no"}
    assert "ceo_override" not in veto["memo"]
    over = run(org, {"ceo": "override"}, cost_usd=100_000, value_success=400_000, cash=1_050_000)  # same id: row is updated
    assert over["status"] == "approved_override" and over["memo"]["ceo_override"] is True
    assert over["votes"] == {"vp_launch": "no", "cfo": "no", "ceo": "override"}
    rows = org.decisions()
    assert len(rows) == 1 and rows[0]["status"] == "approved_override" and rows[0]["memo"]["ceo_override"] is True
    assert rows[0]["votes"]["ceo"] == "override"
    assert run(org, {"ceo": "override"}, id="p2", p_success=0.05)["status"] == "rejected"  # no CFO veto to override below 25k


def test_decision_persisted_and_memos_reach_only_approvers(org):
    out = run(org, id="p9", proposer="vp_ventures", cost_usd=5_000, new_business=True, affected=["vp_markets"])
    row = org.decisions()[0]
    assert row["decision_id"] == out["decision_id"] == "p9" and row["status"] == "approved" and row["delta_nev"] == 83_000
    assert row["approvers"] == out["approvers"] and row["votes"] == out["votes"] and row["memo"]["verdict"] == "approve"
    assert row["actions"] == [{"type": "launch", "vehicle": "v1"}]  # drafts only: shadow mode
    for agent in ("ceo", "cfo", "vp_markets"):
        (memo,) = messages.inbox(org, agent, 100, types=("decision_memo",))
        assert memo["sender"] == "vp_ventures" and memo["refs"] == ["org_decisions:p9"]
        assert memo["body"] == {"title": "Launch 2", "delta_nev": 83_000, "cost_usd": 5_000, "verdict": "approve",
                                "approvers": out["approvers"], "decision_id": "p9"}
    for agent in ("vp_ventures", "vp_launch", "vp_orbital", "vp_infra"):
        assert messages.inbox(org, agent, 100) == []
    assert len(org.messages()) == 3


def test_owner_incentive_is_a_separate_line_and_cannot_beat_the_reserve():
    from ground_segment.org import scoring

    base = {"p_success": 0.1, "value_success": 300_000.0, "value_loss": 0.0, "cost_usd": 500_000.0,
            "sources": {k: "test" for k in scoring.SOURCED_INPUTS}}
    plain = scoring.score_proposal(base, 2_000_000.0, 1000)
    assert plain["verdict"] == "reject" and "incentive_usd" not in plain and plain["delta_nev"] == -470_000.0
    lifted = scoring.score_proposal({**base, "incentive_usd": 600_000.0}, 2_000_000.0, 1000)
    assert lifted["verdict"] == "approve" and lifted["base_delta_nev"] == -470_000.0
    assert lifted["incentive_usd"] == 600_000.0 and lifted["delta_nev"] == 130_000.0
    assert scoring.score_proposal({**base, "incentive_usd": 600_000.0}, 1_400_000.0, 1000)["verdict"] == "veto_reserve"
