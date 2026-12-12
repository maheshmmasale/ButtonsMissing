"""Verify live TLS connection and schema initialization on Azure PostgreSQL Flexible Server."""

from __future__ import annotations

import pathlib
import socket
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from deploy.provision_postgres import ENV_PATH, load_env  # noqa: E402
from ground_segment.db import GroundStore  # noqa: E402


def main() -> int:
    env = load_env(ENV_PATH)
    db_url = env.get("DATABASE_URL", "")
    if not db_url:
        raise RuntimeError("DATABASE_URL is empty in .env")

    host = f"{env['PG_SERVER_NAME']}.postgres.database.azure.com"
    with socket.create_connection((host, 5432), timeout=5.0):
        pass

    store = GroundStore(database_url=db_url)
    try:
        cursor = store.get_cursor()
        print(f"CONNECTED OK! backend={store.backend_name}, cursor={cursor}", flush=True)
        store.set_cache("pg_smoke_test", {"ok": True})
        cached = store.get_cache("pg_smoke_test")
        assert cached and cached["data"]["ok"] is True
        print("SCHEMA & KV UPSERT VERIFIED ON LIVE AZURE POSTGRESQL!", flush=True)
        return 0
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
