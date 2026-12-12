"""Offline test for the dashboard ledger: a server rewind must not look like unexplained income."""
import json

from economy.dashboard import State


def pulse(epoch, seq, tick, cash):
    return {"recv_ts": float(seq), "stream_epoch": epoch,
            "packet": {"kind": "telemetry_pulse", "seq": seq, "tick": tick, "data": {"cash": cash, "credit_debt": 0.0}}}


def test_server_rewind_is_labelled_not_unexplained(tmp_path):
    # recorded 12 Dec: epoch 8 charged $750 + $2,750 at ticks 2686-2687, then epoch 9 replayed from tick 2684 without them
    rows = [pulse(8, 1, 2685, 3_349_724.56), pulse(8, 2, 2686, 3_348_974.56), pulse(8, 3, 2687, 3_346_224.56),
            pulse(8, 4, 2702, 3_346_224.56),
            pulse(9, 5, 2684, 3_349_724.56), pulse(9, 6, 2687, 3_349_724.56), pulse(9, 7, 2703, 3_349_724.56)]
    (tmp_path / "stream.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    state = State(tmp_path)
    state.update()
    ledger = state.ledger()
    rewind = [r for r in ledger if r["action"].startswith("SERVER REWIND")]
    assert len(rewind) == 1 and rewind[0]["amount"] == 3_500 and "from tick 2702 to tick 2684" in rewind[0]["action"]
    # the two real charges are still listed, and nothing after the rewind is invented
    assert [round(r["amount"]) for r in ledger if r["action"].startswith("UNEXPLAINED")] == [-750, -2750]
    assert abs(ledger[-1]["total"] - (3_349_724.56 - 4_000_000)) < 0.01 and ledger[-1] is rewind[0]
