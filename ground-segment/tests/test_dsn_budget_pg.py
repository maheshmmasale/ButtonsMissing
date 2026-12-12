"""PostgreSQL DSN budget backend. Skipped unless TEST_PG_URL points at a throwaway database, e.g.

    TEST_PG_URL=postgresql://user@127.0.0.1:5432/dsn pytest tests/test_dsn_budget_pg.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from astrokit import wire

from ground_segment.dsn_budget import PgDsnBackend

URL = os.environ.get("TEST_PG_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_PG_URL not set")

CHILD = """
import sys
sys.path[:0] = sys.argv[1:3]
from astrokit import wire
from ground_segment.dsn_budget import PgDsnBackend
b = wire.DsnBudget(PgDsnBackend(sys.argv[3]), None, lambda: int(sys.argv[4]))
try:
    b.charge("compact"); print("OK")
except wire.StateBudgetExceeded:
    print("REFUSED")
"""


@pytest.fixture(autouse=True)
def _clean_ledger() -> None:
    # Window counts have no upper tick bound (conservative), so earlier runs would leak in.
    PgDsnBackend(URL)  # ensure schema
    import psycopg

    with psycopg.connect(URL) as conn:
        conn.execute("DELETE FROM dsn_budget")
        conn.execute("DELETE FROM dsn_clock")


def _fresh_tick() -> int:
    return 1_000 + uuid.uuid4().int % 1_000_000


def test_pg_windows_restart_and_fail_closed() -> None:
    tick = [_fresh_tick()]
    b = wire.DsnBudget(PgDsnBackend(URL), None, lambda: tick[0])
    b.charge("full")
    with pytest.raises(wire.StateBudgetExceeded):
        b.charge("full")
    with pytest.raises(wire.StateBudgetExceeded):  # "restart": new objects, same DB
        wire.DsnBudget(PgDsnBackend(URL), None, lambda: tick[0] + 5).charge("full")
    tick[0] += 32
    b.charge("full")
    broken = wire.DsnBudget(PgDsnBackend(URL), None, lambda: tick[0])
    broken.backend.database_url = "postgresql://nobody@127.0.0.1:1/none"
    with pytest.raises(wire.BudgetUnavailable):
        broken.charge("compact")


def test_pg_separate_processes_share_one_budget() -> None:
    root = Path(__file__).resolve().parent.parent
    tick = str(_fresh_tick())
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", CHILD, str(root), str(root.parent / "astrokit"), URL, tick],
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(8)
    ]
    out = sorted(p.communicate()[0].strip() for p in procs)
    assert out == ["OK", "OK"] + ["REFUSED"] * 6, out  # compact = 2 per 16 ticks
