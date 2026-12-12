"""cash_drain.py: charge counting from recorded telemetry (read-only DB access)."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import cash_drain  # noqa: E402

from ground_segment.control_loop import ControlLoop  # noqa: E402

LIVE_PULSE = Path(__file__).resolve().parent.parent.parent / "astrokit" / "tests" / "data" / "telemetry_pulse_live.json"


def _make_db(path: Path, cash_by_tick: dict[int, float]) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE stream_packets (stream_epoch INT, seq INT, tick INT, kind TEXT, payload_json TEXT, received_at TEXT)")
    for i, (tick, cash) in enumerate(cash_by_tick.items()):
        conn.execute("INSERT INTO stream_packets VALUES (1, ?, ?, 'telemetry_pulse', ?, '')", (i, tick, json.dumps({"cash": cash})))
    conn.commit()
    conn.close()


def test_counts_single_and_multiple_charges_per_bucket(tmp_path: Path, capsys) -> None:
    cash, series = 1000.0, {}
    drops = {2: 210.0, 5: 420.0, 13: 209.0, 14: 630.0}  # 1, 2, 1, 3 charges
    for t in range(20):
        cash -= drops.get(t, 0.0)
        series[t] = cash
    db = tmp_path / "ledger.db"
    _make_db(db, series)
    down, up = cash_drain.drains(cash_drain.read_cash(str(db)))
    unit = cash_drain.estimate_unit(down)
    assert 208 < unit < 211 and up == []
    b = cash_drain.buckets(down, up, 10, unit)
    assert b[0][0] == 3 and b[10][0] == 4
    assert cash_drain.main(["--db", str(db), "--bucket", "10"]) == 0
    assert "total: 7 charges" in capsys.readouterr().out


def test_read_only_never_modifies_the_db(tmp_path: Path) -> None:
    db = tmp_path / "ledger.db"
    _make_db(db, {1: 100.0, 2: 90.0})
    before = db.read_bytes()
    cash_drain.read_cash(str(db))
    assert db.read_bytes() == before
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        conn.execute("INSERT INTO stream_packets VALUES (1, 9, 9, 'x', '{}', '')")
    except sqlite3.OperationalError:
        pass
    else:
        raise AssertionError("ro connection could write")
    finally:
        conn.close()


def test_increases_are_not_netted_against_charges(tmp_path: Path) -> None:
    db = tmp_path / "ledger.db"
    _make_db(db, {1: 1000.0, 2: 790.0, 3: 1790.0, 4: 1580.0})
    down, up = cash_drain.drains(cash_drain.read_cash(str(db)))
    assert [round(a) for _, a in down] == [210, 210] and [round(a) for _, a in up] == [1000]


def test_live_pulse_fields_drive_the_control_loop_gate() -> None:
    """Real telemetry_pulse field names (home_weather.clearance, assemblies[].assembly_id/link_tier) satisfy is_directive_ready."""
    data = json.loads(LIVE_PULSE.read_text())["data"]
    asm = data["assemblies"][0]
    d = {"min_tick": data["tick"], "require_weather": data["home_weather"]["clearance"],
         "require_assembly_id": asm["assembly_id"], "require_link_tier": asm["link_tier"]}
    assert ControlLoop.is_directive_ready(d, data) == (True, "conditions_met")
    assert ControlLoop.is_directive_ready({**d, "min_tick": data["tick"] + 5}, data)[0] is False
    assert ControlLoop.is_directive_ready({**d, "require_weather": "nonexistent"}, data)[0] is False
