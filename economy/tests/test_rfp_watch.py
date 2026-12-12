"""Offline test for economy.rfp_watch. Run: python3 tests/test_rfp_watch.py  (from economy/), or pytest."""
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from economy import recorder, rfp_watch as w  # noqa: E402

RFPS = json.loads((Path(__file__).parent.parent / "briefing" / "rfps.json").read_text())["rfps"]


class FakeAPI:
    def __init__(self):
        self.data = {"tick": 2000, "rfps": RFPS[:2]}

    def request(self, method, path):
        assert (method, path) == ("GET", "/v1/rfps")
        return self.data


def test_baseline_then_alert_once():
    recorder.DATA = w.DATA = Path(tempfile.mkdtemp())
    api = FakeAPI()
    assert w.sample(api) == []                       # first run: baseline, no alert
    assert w.sample(api) == []                       # nothing new
    new = dict(RFPS[2], id="fresh", bid_deadline_tick=2100, payout=100000.0)
    api.data = {"tick": 2000, "rfps": RFPS[:2] + [new]}
    (alert,) = w.sample(api)
    assert "fresh" in alert and "100 ticks left" in alert and "$10,000" in alert
    assert w.sample(api) == []                       # alerted once only


if __name__ == "__main__":
    test_baseline_then_alert_once()
    print("ok")
