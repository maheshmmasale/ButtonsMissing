"""Shared persistent DSN budget (astrokit.wire.DsnBudget), issue #16.

    python3 tests/test_dsn_budget.py        (pytest also works)
"""
import concurrent.futures
import os
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, ROOT)

from astrokit import wire  # noqa: E402


def make(path, tick, policy=None):
    return wire.DsnBudget(wire.SqliteDsnBackend(path), policy,
                          lambda: tick[0])


def refused(fn):
    try:
        fn()
    except wire.StateBudgetExceeded:
        return True
    return False


def test_metered_kind():
    k = wire.metered_kind
    assert k("/v1/company/state") == "full"
    assert k("/v1/company/telemetry", {"compact": 0}) == "full"
    assert k("/v1/company/telemetry?compact=0") == "full"
    assert k("/v1/company/telemetry") == "compact"
    assert k("/v1/company/telemetry", {"compact": 1}) == "compact"
    assert k("/v1/company/whoami") is None and k("/v1/catalog") is None


def test_policy_defaults_and_env():
    p = wire.DsnPolicy()
    assert p.for_kind("full") == (1, 32) and p.for_kind("compact") == (2, 16)
    q = wire.DsnPolicy.from_env({"SPACERACE_FULL_PER_WINDOW": "3",
                                 "SPACERACE_COMPACT_WINDOW_TICKS": " 8 "})
    assert q.for_kind("full") == (3, 32) and q.for_kind("compact") == (2, 8)
    for bad in ({"SPACERACE_FULL_PER_WINDOW": "x"},
                {"SPACERACE_FULL_PER_WINDOW": "-1"}):
        try:
            wire.DsnPolicy.from_env(bad)
        except ValueError:
            continue
        raise AssertionError(bad)
    try:
        wire.DsnPolicy(full_window=0)
    except ValueError:
        pass
    else:
        raise AssertionError("zero window accepted")


def test_windows_enforced_and_roll_over():
    with tempfile.TemporaryDirectory() as tmp:
        tick = [100]
        b = make(os.path.join(tmp, "b.db"), tick)
        b.charge("full")
        assert refused(lambda: b.charge("full"))
        tick[0] = 131                       # 31 ticks later: still in window
        assert refused(lambda: b.charge("full"))
        tick[0] = 132                       # 32 ticks later: free again
        b.charge("full")
        assert refused(lambda: b.charge("full"))
        # compact: 2 per 16 ticks, independent of full
        tick[0] = 200
        b.charge("compact"); b.charge("compact")
        assert refused(lambda: b.charge("compact"))
        tick[0] = 215
        assert refused(lambda: b.charge("compact"))
        tick[0] = 216
        b.charge("compact")
        # sliding window: a pull at the end of one aligned window and one at
        # the start of the next would double-bill; both are refused here
        tick[0] = 295
        b.charge("full")
        tick[0] = 296
        assert refused(lambda: b.charge("full"))


def test_restart_does_not_reset_budget():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "b.db")
        make(path, [10]).charge("full")
        for _ in range(3):                  # crash loop: new objects each time
            assert refused(lambda: make(path, [12]).charge("full"))


def test_threads_with_separate_connections_share_one_budget():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "b.db")
        make(path, [1])                     # create schema
        results, barrier = [], threading.Barrier(8)

        def worker():
            b = make(path, [500])           # own backend = own connection
            barrier.wait()
            results.append(not refused(lambda: b.charge("full")))

        ts = [threading.Thread(target=worker) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        assert sorted(results) == [False] * 7 + [True], results


CHILD = """
import sys
sys.path.insert(0, sys.argv[1])
from astrokit import wire
b = wire.DsnBudget(wire.SqliteDsnBackend(sys.argv[2]), None, lambda: 900)
try:
    b.charge("compact"); print("OK")
except wire.StateBudgetExceeded:
    print("REFUSED")
"""


def test_separate_processes_share_one_budget():
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "b.db")
        make(path, [1])
        procs = [subprocess.Popen([sys.executable, "-I", "-c", CHILD, ROOT,
                                   path], stdout=subprocess.PIPE, text=True)
                 for _ in range(6)]
        out = sorted(p.communicate()[0].strip() for p in procs)
        assert out == ["OK", "OK"] + ["REFUSED"] * 4, out   # compact = 2/16t


def test_fail_closed():
    with tempfile.TemporaryDirectory() as tmp:
        b = wire.DsnBudget(wire.SqliteDsnBackend(os.path.join(tmp, "b.db")))
        try:                                # no tick source, empty clock
            b.charge("full")
        except wire.BudgetUnavailable:
            pass
        else:
            raise AssertionError("allowed with unknown tick")
        b.observe_tick(40)                  # e.g. from whoami
        b.charge("full")
        # tick 0 / None are "unknown"
        c = make(os.path.join(tmp, "c.db"), [0])
        assert isinstance(_raises(lambda: c.charge("full")),
                          wire.BudgetUnavailable)
        # backend that blows up mid-charge
        class Broken:
            def clock(self): return 5
            def try_charge(self, *a): raise OSError("disk gone")
        assert isinstance(_raises(lambda: wire.DsnBudget(Broken()).charge(
            "full")), wire.BudgetUnavailable)
        try:
            wire.SqliteDsnBackend("")
        except ValueError:
            pass
        else:
            raise AssertionError("empty path accepted")


def _raises(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        return exc
    raise AssertionError("did not raise")


def test_zero_allowance_refuses_everything():
    with tempfile.TemporaryDirectory() as tmp:
        b = make(os.path.join(tmp, "b.db"), [10],
                 wire.DsnPolicy(full_limit=0))
        assert refused(lambda: b.charge("full"))


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn(); n += 1; print("PASS", name)
    print("all %d passed" % n)
