import asyncio

from ground_segment.db import GroundStore
from ground_segment.org.github_tasks import GithubTasks, issue_body
from ground_segment.org.store import OrgStore

ORG = "buttons"
REPO = "acme/org-tasks"


class Resp:
    def __init__(self, status_code, data=None):
        self.status_code = status_code
        self._data = data or {}

    def json(self):
        return self._data


class FakeHttp:
    """Scripted POST responses: an int is a status code, an Exception is raised. Default is 201."""

    def __init__(self, script=()):
        self.script = list(script)
        self.calls = []

    async def post(self, url, json=None, headers=None):
        self.calls.append({"url": url, "json": json, "headers": headers})
        item = self.script.pop(0) if self.script else 201
        if isinstance(item, Exception):
            raise item
        n = len(self.calls)
        return Resp(item, {"number": 100 + n, "html_url": f"https://github.com/{REPO}/issues/{100 + n}"})


def make(tmp_path):
    return OrgStore(GroundStore(db_path=str(tmp_path / "t.db")))


def test_one_issue_per_human_task_and_none_for_ai_tasks(tmp_path):
    s = make(tmp_path)
    h1 = s.add_task(ORG, "human:launch_director", "Approve launch window", 10, due_tick=50, detail={"window": "A"})
    ai = s.add_task(ORG, "vp_launch", "Plan orbit", 10)
    h2 = s.add_task(ORG, "human:cfo", "Sign budget", 11)
    http = FakeHttp()
    gh = GithubTasks(ORG, REPO, "tok", http=http, store=s)
    created = asyncio.run(gh.sync())
    assert [c["task_id"] for c in created] == [h1, h2]
    assert len(http.calls) == 2
    call = http.calls[0]
    assert call["url"] == f"https://api.github.com/repos/{REPO}/issues"
    assert call["headers"] == {"Authorization": "Bearer tok", "Accept": "application/vnd.github+json",
                               "User-Agent": "buttonsmissing-org"}
    assert call["json"]["labels"] == ["ready", "human"]
    assert call["json"]["title"] == "[org] Approve launch window"
    links = gh.links(ORG)
    assert set(links) == {h1, h2}
    assert links[h1].endswith("/101") and links[h2].endswith("/102")
    assert ai not in links


def test_second_sync_creates_nothing_new(tmp_path):
    s = make(tmp_path)
    s.add_task(ORG, "human:launch_director", "Approve launch", 10)
    http = FakeHttp()
    gh = GithubTasks(ORG, REPO, "tok", http=http, store=s)
    assert len(asyncio.run(gh.sync())) == 1
    assert asyncio.run(gh.sync()) == []
    assert len(http.calls) == 1


def test_failed_post_is_retried_next_sync(tmp_path):
    s = make(tmp_path)
    tid = s.add_task(ORG, "human:launch_director", "Approve launch", 10)
    http = FakeHttp(script=[500, ConnectionError("network down")])
    gh = GithubTasks(ORG, REPO, "tok", http=http, store=s)
    assert asyncio.run(gh.sync()) == []
    assert gh.links(ORG) == {}
    assert asyncio.run(gh.sync()) == []
    created = asyncio.run(gh.sync())
    assert [c["task_id"] for c in created] == [tid]
    assert len(http.calls) == 3
    assert gh.links(ORG)[tid].endswith("/103")


def test_max_per_run_is_respected(tmp_path):
    s = make(tmp_path)
    ids = [s.add_task(ORG, "human:launch_director", f"Task {i}", i) for i in range(5)]
    http = FakeHttp()
    gh = GithubTasks(ORG, REPO, "tok", http=http, max_per_run=3, store=s)
    first = asyncio.run(gh.sync())
    assert len(first) == 3 and len(http.calls) == 3
    second = asyncio.run(gh.sync())
    assert len(second) == 2 and len(http.calls) == 5
    assert asyncio.run(gh.sync()) == []
    filed = {c["task_id"] for c in first + second}
    assert filed == set(ids)


def test_disabled_without_token_makes_no_http_calls(tmp_path):
    s = make(tmp_path)
    s.add_task(ORG, "human:launch_director", "Approve launch", 10)
    http = FakeHttp()
    gh = GithubTasks(ORG, REPO, "", http=http, store=s)
    assert not gh.enabled()
    assert asyncio.run(gh.sync()) == []
    assert http.calls == []
    assert GithubTasks(ORG, "", "tok", http=http, store=s).enabled() is False
    assert asyncio.run(GithubTasks(ORG, "", "tok", http=http, store=s).sync()) == []
    assert http.calls == []


def test_credentials_are_redacted_in_body(tmp_path):
    task = {"task_id": "t1", "org": ORG, "assignee": "human:launch_director",
            "title": "Rotate key sr-abcd1234efgh", "due_tick": None,
            "detail": {"note": "use sk-ant-api03-SECRETVALUE123 for the run"}}
    out = issue_body(task)
    assert "sr-abcd1234efgh" not in out["title"] and "sr-abcd1234efgh" not in out["body"]
    assert "SECRETVALUE" not in out["body"] and "sk-ant-api03" not in out["body"]
    assert "[redacted]" in out["body"] and "[redacted]" in out["title"]
    assert "Filed automatically by the org loop." in out["body"]
    assert "Assignee role:** launch_director" in out["body"]

    s = make(tmp_path)
    s.add_task(ORG, "human:launch_director", "Rotate key sr-abcd1234efgh", 10,
               detail={"note": "use sk-ant-api03-SECRETVALUE123"})
    http = FakeHttp()
    asyncio.run(GithubTasks(ORG, REPO, "tok", http=http, store=s).sync())
    sent = http.calls[0]["json"]
    assert "SECRETVALUE" not in sent["body"] and "sr-abcd1234efgh" not in sent["title"]


def test_title_is_capped_at_120_chars():
    out = issue_body({"org": ORG, "assignee": "human:cfo", "title": "x" * 300})
    assert len(out["title"]) <= 120
    assert out["title"].startswith("[org] ")
