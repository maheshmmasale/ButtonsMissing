from ground_segment.db import GroundStore
from ground_segment.org import charters
from ground_segment.org.store import OrgStore


def make(tmp_path):
    return OrgStore(GroundStore(db_path=str(tmp_path / "o.db")))


def test_charters_access_and_approvals():
    assert set(charters.agents()) == {"ceo", "vp_launch", "vp_orbital", "vp_markets", "cfo", "vp_infra", "vp_ventures"}
    assert charters.can_read("vp_launch", "flight_traces") and not charters.can_read("vp_markets", "flight_traces")
    assert charters.can_read("ceo", "org_reports:vp_launch") and not charters.can_read("vp_launch", "org_reports:vp_markets")
    assert charters.can_read("vp_launch", "org_reports:own")
    assert charters.approvers("vp_launch", 10_000) == ["vp_launch"]
    assert charters.approvers("vp_launch", 100_000) == ["vp_launch", "cfo"]
    assert charters.approvers("vp_ventures", 5_000, new_business=True, affected=("vp_markets",)) == ["ceo", "cfo", "vp_ventures", "vp_markets"]
    assert charters.serves("vp_launch", "delivery_quote")["out"] == ["feasible", "p_success", "cost_usd", "earliest_tick"]


def test_store_roundtrip(tmp_path):
    s = make(tmp_path)
    g = s.set_goal("vp_launch", "ceo", "Reach orbit again", "launch_success_rate", 0.95, 100, deadline_tick=400, budget_usd=5e5)
    s.set_goal("vp_launch", "ceo", "Reach orbit again", "launch_success_rate", 0.97, 120)
    assert len(s.goals("vp_launch")) == 1 and s.goals()[0]["target"] == 0.97 and g == "vp_launch:launch_success_rate"
    t = s.add_task("vp_launch", "flight_engineer", "Qualify ascent", 100, goal_id=g, task_id="t1")
    s.add_task("vp_launch", "flight_engineer", "dup", 101, task_id="t1")
    assert [x["title"] for x in s.tasks("vp_launch")] == ["Qualify ascent"] and t == "t1"
    s.add_report("vp_launch", 100, "amber", {"launch_success_rate": 0.5}, "one RUD", "need budget")
    assert s.latest_reports()["vp_launch"]["kpis"] == {"launch_success_rate": 0.5}
    s.post_message("alert", "vp_infra", "vp_launch", 100, 160, {"severity": "high"})
    assert s.messages(recipient="vp_launch")[0]["body"] == {"severity": "high"} and s.messages(recipient="cfo") == []
    d = s.record_decision("vp_launch", "Launch 2", "launch", 2e5, 5e5, {"p": 0.9}, ["vp_launch", "cfo"], {"cfo": "yes"}, "approved", [], 100)
    assert s.decisions()[0]["decision_id"] == d and s.decisions()[0]["votes"] == {"cfo": "yes"}
    assert s.raise_attention("k1", "vp_launch", "high", "deadline", "late", 100) is True
    assert s.raise_attention("k1", "vp_launch", "high", "deadline", "late", 101) is False
    s.handle_attention("k1")
    assert s.attention("vp_launch") == [] and s.raise_attention("k1", "vp_launch", "high", "deadline", "late", 102) is True
