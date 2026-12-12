import asyncio
import csv
from io import StringIO

from ground_segment.db import GroundStore
from scripts.swarm_replay import replay


def test_snapshot_replay_is_offline_and_read_only(tmp_path):
    path = tmp_path / "source.db"
    db = GroundStore(db_path=str(path))
    db.reset_epoch(1)
    for seq in (1, 2, 25):
        db.persist_packet(
            1,
            dict(
                seq=seq,
                tick=seq,
                kind="telemetry_pulse",
                data=dict(cash=2_000_000, credit_debt=60_000, tick=seq),
            ),
        )
    db.close()
    before = path.read_bytes()
    output = StringIO()
    assert asyncio.run(replay(path, {"enabled": ["trader"]}, output)) == 2
    rows = list(csv.DictReader(output.getvalue().splitlines()))
    assert [r["tick"] for r in rows] == ["1", "25"]
    assert all("repay" in r["candidates"] and r["agreement"] == "True" for r in rows)
    assert path.read_bytes() == before
    import subprocess
    import os
    from pathlib import Path
    import sys
    result = subprocess.run(
        [sys.executable, "-m", "scripts.swarm_replay", "--db", str(path)],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "astrokit")},
        check=True, text=True, capture_output=True,
    )
    assert result.stdout == output.getvalue()
    assert "USD 0.00" in result.stderr
