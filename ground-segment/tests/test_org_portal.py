import json

from fastapi.testclient import TestClient

from ground_segment.db import GroundStore
from ground_segment.org import charters, portal
from ground_segment.org.store import OrgStore

XSS = "<script>alert(1)</script>"
SECRET = "sr-live_abcdef0123456789"
FACTS = {"tick": 4200, "ticks_left": None, "nev": 1_234_000.0, "rank": 3, "teams": 12, "cash": 45_000.0,
         "orbit_achieved": True, "revenue_per_tick": None}
LOOP = {"pulses": 17, "last_pulse_s_ago": 2.4, "llm_calls": 5, "llm_usd": 0.42, "started_at": "2026-12-12T10:00:00+00:00"}


def make(tmp_path):
    s = OrgStore(GroundStore(db_path=str(tmp_path / "o.db")))
    s.set_goal("vp_launch", "ceo", "Reach orbit again", "launch_success_rate", 0.95, 4100, deadline_tick=4600, budget_usd=5e5)
    s.add_task("vp_launch", "flight_engineer", "Qualify ascent program", 4100, due_tick=4300, task_id="t1")
    s.add_task("vp_launch", "qualification", "Old task", 4000, task_id="t0")
    s.update_task("t0", "done")
    s.add_report("vp_launch", 4150, "amber", {"launch_success_rate": 0.5, "boosters_recovered": 1}, "one RUD on ascent")
    s.post_message("service_request", "vp_markets", "vp_launch", 4160, 4220,
                   {"interface": "delivery_quote", "args": {"payload_t": 4, "node": "LEO", "note": XSS, "key": SECRET},
                    "raw_blob": "x" * 600})
    s.post_message("alert", "vp_infra", "vp_launch", 4170, 4230, {"severity": "high", "summary": f"data gap {XSS}"})
    s.raise_attention("k1", "vp_launch", "high", "deadline", "Ascent qualification is late", 4180)
    s.record_decision("vp_launch", "Launch Falcon-2 to LEO", "launch", 2e5, 5.5e5,
                      {"p_success": 0.9, "value_success": 1e6, "value_loss": 3e5, "cost_usd": 2e5,
                       "expected_earnings": 1.2e5, "delta_nev": 5.5e5, "verdict": "approve", "ceo_override": False,
                       "internal_notes": "do not show"},
                      ["vp_launch", "cfo"], {"vp_launch": "yes", "cfo": "yes"}, "approved",
                      [{"type": "launch", "vehicle": "falcon-2"}, {"type": "burn"}], 4190)
    s.record_decision("vp_ventures", "Lunar ice pilot", "new_business", 4e5, -1e5, {"verdict": "reject"},
                      ["ceo", "cfo", "vp_ventures"], {"cfo": "no"}, "vetoed", [], 4195)
    s.record_decision("vp_markets", "Bid on relay RFP", "rfp_bid", 1e4, -5e3, {"verdict": "reject"},
                      ["vp_markets"], {"vp_markets": "no"}, "rejected", [], 4192)
    s.record_decision("vp_orbital", "Repair station despite reserve", "repair", 9e4, 2e4,
                      {"verdict": "veto_reserve", "ceo_override": True},
                      ["vp_orbital", "cfo"], {"cfo": "no", "ceo": "override"}, "approved_override", [], 4191)
    return s


def keys_of(node):
    if isinstance(node, dict):
        for k, v in node.items():
            yield k
            yield from keys_of(v)
    elif isinstance(node, list):
        for v in node:
            yield from keys_of(v)


def strings_of(node):
    if isinstance(node, dict):
        for k, v in node.items():
            yield k
            yield from strings_of(v)
    elif isinstance(node, list):
        for v in node:
            yield from strings_of(v)
    elif isinstance(node, str):
        yield node


def test_snapshot_structure_and_counts(tmp_path):
    snap = portal.snapshot(make(tmp_path), FACTS, mode="shadow", loop=LOOP)
    assert json.loads(json.dumps(snap)) == snap  # JSON-serializable, lossless
    assert set(snap) == {"company", "mode", "loop", "org", "feed", "decisions", "access_matrix", "sharing_rules", "counts",
                    "capabilities", "capability_summary", "build_backlog"}
    assert snap["mode"] == "shadow" and snap["loop"]["pulses"] == 17
    assert snap["company"]["tick"] == 4200 and snap["company"]["ticks_left"] == 10080 - 4200
    assert snap["company"]["nev"] == 1_234_000.0 and snap["company"]["revenue_per_tick"] is None

    assert [a["agent"] for a in snap["org"]] == charters.agents()
    by = {a["agent"]: a for a in snap["org"]}
    assert by["ceo"]["title"] == "CEO" and by["cfo"]["title"] == "CFO" and by["vp_launch"]["title"] == "VP Launch & Flight"
    vl = by["vp_launch"]
    assert vl["reports_to"] == "ceo" and vl["mission"] == "Fly safely, often and further"
    assert vl["status"] == "amber" and vl["kpis"]["launch_success_rate"] == 0.5 and vl["top_risk"] == "one RUD on ascent"
    assert vl["kpi_names"] == charters.charter("vp_launch")["kpis"] and "stand_run<=4000" in vl["decides_alone"]
    assert vl["goals"] == [{"objective": "Reach orbit again", "kpi": "launch_success_rate", "target": 0.95,
                            "deadline_tick": 4600, "budget_usd": 5e5, "set_by": "ceo"}]
    assert vl["open_attention"] == [{"severity": "high", "kind": "deadline", "summary": "Ascent qualification is late", "tick": 4180}]
    assert vl["open_tasks"] == [{"title": "Qualify ascent program", "assignee": "flight_engineer", "due_tick": 4300, "status": "open"}]
    assert by["cfo"]["status"] == "unknown" and by["cfo"]["kpis"] == {} and by["cfo"]["goals"] == []

    assert [m["type"] for m in snap["feed"]] == ["alert", "service_request"]  # newest first
    alert, req = snap["feed"]
    assert set(alert) == {"tick", "at", "type", "sender", "recipient", "summary"}
    assert alert["summary"].startswith("high: data gap") and alert["sender"] == "vp_infra" and alert["recipient"] == "vp_launch"
    assert req["summary"].startswith("delivery_quote(payload_t=4, node=LEO")

    assert [d["title"] for d in snap["decisions"]] == ["Lunar ice pilot", "Bid on relay RFP",
                                                       "Repair station despite reserve", "Launch Falcon-2 to LEO"]
    d = snap["decisions"][3]
    assert d["n_actions"] == 2 and d["status"] == "approved" and d["approvers"] == ["vp_launch", "cfo"]
    assert d["votes"] == {"vp_launch": "yes", "cfo": "yes"} and d["cost_usd"] == 2e5 and d["delta_nev"] == 5.5e5
    assert set(d["memo"]) == set(portal.MEMO_KEYS) and d["memo"]["p_success"] == 0.9 and d["memo"]["verdict"] == "approve"

    assert snap["access_matrix"]["vp_markets"] == charters.charter("vp_markets")["reads"]
    assert set(snap["access_matrix"]) == set(charters.agents()) and "pull_not_push" in snap["sharing_rules"]
    assert snap["counts"] == {"goals": 1, "open_tasks": 1, "open_attention": 1, "messages": 2,
                              "decisions_approved": 2, "decisions_rejected": 2}

    # nothing raw, nothing secret, nothing long
    assert not {"body", "actions", "body_json", "actions_json", "internal_notes"} & set(keys_of(snap))
    blob = json.dumps(snap)
    assert SECRET not in blob and "abcdef0123456789" not in blob and "[redacted]" in blob and "x" * 300 not in blob
    assert max(len(s) for s in strings_of(snap)) <= 240


def test_redaction_and_money():
    assert portal.redact("key sk-ant-api03-AbC_123-xyz and deadbeef" + "0" * 32) == "key [redacted] and [redacted]"
    assert "hunter2" not in portal.redact("password=hunter2 ok") and len(portal.redact("y" * 1000)) == 240
    assert portal.fmt_money(1_234_000) == "$1.23M" and portal.fmt_money(45_000) == "$45.0k"
    assert portal.fmt_money(-2500) == "-$2.5k" and portal.fmt_money(0.42) == "$0.42" and portal.fmt_money(None) == "n/a"


def test_render_html(tmp_path):
    page = portal.render_html(portal.snapshot(make(tmp_path), FACTS, mode="shadow", loop=LOOP))
    assert "<title>ButtonsMissing Org: autonomous company portal</title>" in page
    assert "setInterval(" in page and "location.reload()" in page   # script refresh that pauses while a form is in use
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page   # the page's own tab script is fine
    assert "SHADOW MODE: decisions are recorded, nothing is sent to the game" in page
    for title in ("CEO", "VP Launch &amp; Flight", "VP Orbital Assets", "VP Markets &amp; Sales", "CFO",
                  "VP Infra &amp; Platform Engineering", "VP New Ventures"):
        assert title in page
    assert "Launch Falcon-2 to LEO" in page and "Lunar ice pilot" in page
    assert "$1.23M" in page and "$45.0k" in page and "$550.0k" in page and "90%" in page
    assert "Reach orbit again" in page and "Ascent qualification is late" in page and "Qualify ascent program" in page
    assert "flight_traces" in page and "ΔNEV = P(success)" in page and SECRET not in page

    empty = OrgStore(GroundStore(db_path=str(tmp_path / "e.db")))
    live = portal.render_html(portal.snapshot(empty, {}, mode="live"))
    assert "SHADOW MODE" not in live and "LIVE MODE" in live
    assert "no decisions yet" in live and "no messages yet" in live and "no report yet" in live
    assert "no decisions yet" in portal.render_html({})  # degenerate snapshot still renders


def test_app_routes(tmp_path):
    store = make(tmp_path)
    client = TestClient(portal.create_app(lambda: portal.snapshot(store, FACTS, mode="shadow", loop=LOOP)))

    r = client.get("/")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/html")
    assert r.headers["cache-control"] == "no-store"
    assert "SHADOW MODE" in r.text and "Launch Falcon-2 to LEO" in r.text and "<script>alert(1)" not in r.text

    r = client.get("/org.json")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    data = r.json()
    assert data["counts"]["messages"] == 2 and len(data["org"]) == 7
    assert not {"body", "actions"} & set(keys_of(data))
    assert SECRET not in r.text

    assert client.get("/healthz").json() == {"ok": True}
    assert client.post("/").status_code == 405 and client.post("/org.json").status_code == 405  # read-only
    assert client.get("/docs").status_code == 404
