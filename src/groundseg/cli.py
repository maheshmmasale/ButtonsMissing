"""`gs` CLI: whoami | status | ingest | propose <file> [--approve] | gate-check <file> | nev | first-orbit ..."""
from __future__ import annotations

import argparse
import json
import sys


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="gs")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("whoami")
    sub.add_parser("status")
    sub.add_parser("ingest")
    p = sub.add_parser("propose", help="send a proposal JSON through the single-writer gate")
    p.add_argument("file"); p.add_argument("--approve", action="store_true", help="human approval for needs_human items")
    c = sub.add_parser("gate-check", help="validate a proposal without sending (offline)")
    c.add_argument("file")
    sub.add_parser("cases", help="print orbital business cases from the cached catalog")
    a = ap.parse_args(argv)

    if a.cmd == "whoami":
        from .client import SpaceRaceClient
        print(json.dumps(SpaceRaceClient().whoami(), indent=2))
    elif a.cmd == "status":
        from . import store
        from .config import settings
        conn = store.connect(settings().db_path)
        cur = conn.execute("SELECT stream_epoch, last_seq, updated_at FROM stream_cursor").fetchone()
        kinds = {r[0]: r[1] for r in conn.execute("SELECT kind, COUNT(*) FROM stream_packets GROUP BY kind")}
        tel = conn.execute("SELECT * FROM telemetry_ticks ORDER BY tick DESC LIMIT 1").fetchone()
        missions = [dict(r) for r in conn.execute("SELECT mission_id, kind, state, updated_tick FROM missions")]
        gaps = conn.execute("SELECT COUNT(*) FROM gaps").fetchone()[0]
        print(json.dumps({"cursor": dict(cur) if cur else None, "packets": kinds, "gaps": gaps,
                          "latest": dict(tel) if tel else None, "missions": missions}, indent=2, default=str))
    elif a.cmd == "ingest":
        from .ingestor import main as ingest_main
        ingest_main()
    elif a.cmd == "propose":
        from .gate import open_gate
        g = open_gate()
        print(json.dumps(g.submit(json.load(open(a.file)), approved_by_human=a.approve), indent=2, default=str))
    elif a.cmd == "gate-check":
        from . import store
        from .gate import Gate
        g = Gate(store.connect(":memory:"))
        print(json.dumps(g.evaluate(json.load(open(a.file))).as_dict(), indent=2))
    elif a.cmd == "cases":
        from . import economics as e
        cat = e.load_catalog()
        sp = {"propellant_cost_mult": 1.22, "manufacturing_cost_mult": 1.25}
        rem = 10080 - int(cat.get("tick", 0))
        print(json.dumps({"compute_leo": e.compute_station(cat, sp, rem), "power_leo": e.power_station(cat, sp, rem),
                          "power_geo": e.power_station(cat, sp, rem, coupling=1.0, sunlit=0.98)}, indent=2))
    else:
        sys.exit(2)


if __name__ == "__main__":
    main()
