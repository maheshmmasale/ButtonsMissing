"""Replay a SQLite packet snapshot locally. No provider or simulator credentials needed."""

import argparse
import asyncio
import csv
import json
import sqlite3
import sys
from contextlib import closing, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from ground_segment.audit import AuditLog, verify
from ground_segment.db import GroundStore
from ground_segment.missions import MissionEngine
from ground_segment.orchestrator import Decision, Orchestrator
from ground_segment.specialists import SpecialistPool


SECONDS_PER_TICK = 2.5


class Baseline:
    async def choose(self, summary, client):
        return Decision(choice=summary.get("margin_baseline", "WAIT"), reason="margin")


async def replay(source, cfg, output):
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["epoch", "tick", "candidates", "choice", "baseline", "agreement"])
    with (
        closing(
            sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
        ) as snapshot,
        TemporaryDirectory() as tmp,
    ):
        with closing(GroundStore(db_path=str(Path(tmp) / "replay.db"))) as db:
            worker = Orchestrator(
                MissionEngine(db),
                Baseline(),
                SpecialistPool(cfg),
                live=False,
                audit=AuditLog(db),
            )
            previous = None
            rows = snapshot.execute(
                "SELECT stream_epoch, seq, tick, kind, payload_json FROM stream_packets ORDER BY stream_epoch, seq"
            )
            for epoch, seq, tick, kind, payload in rows:
                if previous != epoch:
                    db.reset_epoch(epoch)
                    previous = epoch
                db.persist_packet(
                    epoch, dict(seq=seq, tick=tick, kind=kind, data=json.loads(payload))
                )
                if kind != "telemetry_pulse":
                    continue
                record = await worker.step(None, now=1 + tick * SECONDS_PER_TICK)
                if record is None:
                    continue
                summary = record["summary"]
                ids = [p["id"] for p in summary["proposals"]]
                baseline = summary.get("margin_baseline", "WAIT")
                choice = record["decision"]["choice"]
                writer.writerow(
                    [epoch, tick, "|".join(ids), choice, baseline, choice == baseline]
                )
            report = verify(db)
            if not report["ok"]:
                raise ValueError("Replay audit failed")
            return report["rows"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    parser.add_argument(
        "--config", type=Path, help="Specialist configuration including home_site"
    )
    parser.add_argument(
        "--model",
        choices=["mock"],
        default="mock",
        help="Only offline runs are enabled",
    )
    args = parser.parse_args()
    config = (
        json.loads(args.config.read_text())
        if args.config
        else {"enabled": ["trader", "fdir", "flight_engineer", "rfp_bidder"]}
    )
    output = sys.stdout
    with redirect_stdout(sys.stderr):
        count = asyncio.run(replay(args.db, config, output))
    print(
        f"{count} verified decisions, USD 0.00, offline baseline only", file=sys.stderr
    )
