"""Capability map, platform build requests and their portal rendering."""

from __future__ import annotations

import json
from pathlib import Path

from ground_segment.org import capabilities, charters
from ground_segment.org.agents import Company
from ground_segment.org.portal import render_html, snapshot
from ground_segment.org.store import OrgStore
from tests.test_org_agents import ledger, run


def test_summary_matches_json():
    raw = json.loads(capabilities.PATH.read_text())["agents"]
    s = capabilities.summary()
    for agent, rows in raw.items():
        for st in ("built", "partial", "missing"):
            assert s[agent][st] == sum(1 for r in rows if r["status"] == st)
    assert s["total"]["missing"] == sum(s[a]["missing"] for a in raw)
    ms = capabilities.missing("ceo")
    assert [m["status"] for m in ms] == sorted((m["status"] for m in ms), key=lambda x: x != "missing")
    sl = capabilities.slug("Strategic review by Claude, with a shared cached prefix!")
    assert sl == sl.lower() and len(sl) <= 40 and sl.replace("-", "").isalnum()


def test_charter_copies_identical():
    docs = Path(charters.PATH).parents[3] / "docs" / "org-charters.json"
    assert docs.read_bytes() == charters.PATH.read_bytes()
    assert charters.charter("vp_infra")["title"] == "VP Infra & Platform Engineering"


def test_build_request_round_trip_is_idempotent(tmp_path):
    org = OrgStore(ledger(tmp_path))
    company = Company(org)
    company.facts = {"tick": 100}
    args = {"capability": "Live telemetry replay", "needed_by_tick": 700, "reason": "blocks goal of vp_launch"}
    r1 = company.ask("vp_launch", "vp_infra", "build_request", args)
    r2 = company.ask("vp_launch", "vp_infra", "build_request", args)
    assert r1 == r2 == {"accepted": True, "task_id": "build:live-telemetry-replay", "eta_tick": 700}
    tasks = [t for t in org.tasks(org="vp_infra") if t["task_id"].startswith("build:")]
    assert len(tasks) == 1 and tasks[0]["assignee"] == "platform_eng" and tasks[0]["detail"]["reason"] == "blocks goal of vp_launch"


def test_cycle_files_build_requests_and_portal_shows_them(tmp_path):
    db, org, company = run(tmp_path, cycles=1)
    builds = [t for t in org.tasks(org="vp_infra", limit=1000) if t["task_id"].startswith("build:")]
    assert builds
    reqs = [m for m in org.messages(limit=1000) if m["type"] == "service_request" and m["body"].get("interface") == "build_request"]
    assert reqs
    n = len(builds)
    company.last_ceo = None
    company.cycle(company.facts, [])   # next CEO review: same task ids, no duplicates
    assert len([t for t in org.tasks(org="vp_infra", limit=1000) if t["task_id"].startswith("build:")]) == n

    loop = {"ceo_directive": {"directive": "Ship the first revenue asset", "focus_org": "vp_orbital", "tick": 101},
            "llm": {"calls": 3, "usd": 0.12, "cache_read_tokens": 900, "cache_write_tokens": 100, "input_tokens": 50,
                    "output_tokens": 40, "cache_hit_ratio": 0.9}}
    snap = snapshot(org, company.facts, loop=loop)
    assert snap["capabilities"]["ceo"] and snap["capability_summary"]["total"] and snap["build_backlog"]
    page = render_html(snap)
    assert "Platform build backlog" in page and "Capabilities: what each org can do today" in page
    assert "CEO directive:" in page and "Ship the first revenue asset" in page
    assert "Claude calls: 3" in page and "90%" in page and "can do:" in page
    plain = render_html(snapshot(org, company.facts))
    assert "CEO directive" not in plain and "Claude calls" not in plain
