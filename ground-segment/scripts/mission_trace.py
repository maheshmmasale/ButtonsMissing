"""Offline by default. Export one selected mission separately from the control loop."""

import argparse
import json
import os

import httpx

from ground_segment.config import load_settings
from ground_segment.db import GroundStore
from ground_segment.durable_trace import events, export


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mission_id")
    parser.add_argument("--send", action="store_true")
    args = parser.parse_args()
    settings = load_settings()
    store = GroundStore(settings.database_url, settings.db_path)
    try:
        if not store._fetchone(
            "SELECT 1 FROM mission_log WHERE mission_id=?", (args.mission_id,)
        ):
            raise SystemExit("No committed transitions for this mission")
        if not args.send:
            for event in events(store, args.mission_id):
                print(json.dumps(event))
            return
        with httpx.Client(timeout=5, trust_env=False) as client:
            count = export(
                store,
                args.mission_id,
                os.getenv("DURABLE_TRACE_URL", ""),
                settings.durable_api_key,
                client,
            )
            print(f"Newly accepted events: {count}")
    except httpx.HTTPError as exc:
        raise SystemExit(f"Trace export failed: {type(exc).__name__}") from None
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    finally:
        store.close()


if __name__ == "__main__":
    main()
