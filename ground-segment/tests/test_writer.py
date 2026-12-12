import asyncio
import os
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from ground_segment.config import load_settings
from ground_segment.control_loop import ControlLoop
from ground_segment.db import GroundStore
from ground_segment.writer import Writer


@pytest.mark.parametrize("pg", [False, True])
def test_two_writers_and_loss(tmp_path, pg):
    url = os.getenv("SWARM_TEST_PG_URL", "") if pg else ""
    if pg and not url:
        pytest.skip("Isolated PostgreSQL required")
    settings = replace(
        load_settings(), database_url=url, db_path=str(tmp_path / "test.db")
    )
    a, b = Writer(settings), Writer(settings)
    store = GroundStore(db_path=settings.db_path)
    try:
        assert a.acquire() and not b.acquire()
        assert a.status()["holder"] and not b.status()["holder"]
        a.handle.close()
        assert not a.valid() and b.acquire()
        gate = AsyncMock()
        loop = ControlLoop(settings, store, None, gate=gate)
        loop.writer = a
        store.enqueue_directive(
            idempotency_key="test", actions=[{"kind": "repay_credit", "amount": 1}]
        )
        assert asyncio.run(loop.step_once()) == 0
        gate.submit.assert_not_awaited()
    finally:
        a.close()
        b.close()
        store.close()


def test_remote_manual_writer_requires_shared_db(monkeypatch):
    from ground_segment.launch import Stop, make_gate

    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(Stop, match="shared PostgreSQL"):
        make_gate("https://simulation.invalid", "test")


def test_supervisor_takeover(tmp_path):
    async def run():
        settings = replace(
            load_settings(), database_url="", db_path=str(tmp_path / "shared.db")
        )
        a, b = Writer(settings), Writer(settings)
        stop = asyncio.Event()

        class Control:
            async def run_forever(self, stop):
                await stop.wait()

        async def wait_holder(lease):
            while not lease.valid():
                await asyncio.sleep(0.02)

        first = asyncio.create_task(a.run(Control(), None, stop))
        second = asyncio.create_task(b.run(Control(), None, stop))
        try:
            await asyncio.wait_for(wait_holder(a), 1)
            assert not b.valid()
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            await asyncio.wait_for(wait_holder(b), 10)
            assert b.valid() and not a.valid()
        finally:
            stop.set()
            first.cancel()
            second.cancel()
            await asyncio.gather(first, second, return_exceptions=True)

    asyncio.run(run())
