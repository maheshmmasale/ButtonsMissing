import json

import httpx
import pytest
from test_orchestrator import candidate, replay

from ground_segment.db import GroundStore
from ground_segment.durable_trace import events, export

RECEIVER = "https://example.durableintel.com/test-only"


@pytest.fixture
def ledger(tmp_path):
    db = GroundStore(db_path=str(tmp_path / "trace.db"))
    replay(db)
    yield db
    db.close()


def test_committed_trace(ledger):
    records = list(events(ledger, candidate().mid))
    assert records[0]["data"]["phase"] == "SENT"
    assert records[0]["data"]["evidence"] == []
    assert records[-1]["data"]["phase"] == "DONE"
    assert records[-1]["data"]["evidence"] == [
        {
            "role": "receipt",
            "stream_epoch": 1,
            "seq": 3,
            "tick": 3,
            "kind": "action_receipt",
        }
    ]
    assert "asm1" not in json.dumps(records)
    assert list(events(ledger, "missing")) == []
    ledger._execute("DELETE FROM mission_verifications")
    with pytest.raises(ValueError, match="no recorded packet"):
        list(events(ledger, candidate().mid))


def test_delivery_replay(ledger, capsys):
    ids = []

    def handler(req):
        event = json.loads(req.content)
        assert req.headers["Authorization"] == "Bearer fake-key"
        assert req.headers["content-type"] == "application/cloudevents+json"
        assert req.headers["idempotency-key"] == event["id"]
        ids.append(event["id"])
        return httpx.Response(503 if len(ids) == 2 else 202, text="private")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        args = (ledger, candidate().mid, RECEIVER, "fake-key", client)
        with pytest.raises(ValueError, match="503"):
            export(*args)
        assert export(*args) == len(list(events(ledger, candidate().mid))) - 1
        assert export(*args) == 0
        assert ids[0] != ids[1] == ids[2]
        output = capsys.readouterr().out
        assert "fake-key" not in output and "private" not in output


@pytest.mark.parametrize(
    ("url", "key"),
    [
        (RECEIVER, ""),
        (RECEIVER, "placeholder"),
        ("http://example.durableintel.com/", "fake"),
        ("https://durableintel.com.example.org/", "fake"),
    ],
)
def test_missing_configuration(ledger, url, key):
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda req: pytest.fail("must not call"))
        ) as client,
        pytest.raises(ValueError),
    ):
        export(ledger, candidate().mid, url, key, client)


def test_offline_cli(ledger, monkeypatch, capsys):
    from scripts.mission_trace import main

    monkeypatch.setenv("DB_PATH", ledger.db_path)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr("sys.argv", ["mission_trace", candidate().mid])
    monkeypatch.setattr(httpx.Client, "post", lambda *a, **k: pytest.fail("offline"))
    capsys.readouterr()
    main()
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == list(
        events(ledger, candidate().mid)
    )
