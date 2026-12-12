"""Shared, persistent DSN budget for the async client (issue #16).

Same table layout and semantics as astrokit.wire.SqliteDsnBackend (which this
reuses for SQLite); adds a PostgreSQL backend for Azure. The ledger DB is the
one ground-segment already uses, so a restart, a crash loop or N processes
share one allowance per window.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable

from astrokit import wire

from .config import Settings

_ADVISORY_LOCK_KEY = 7311016  # serialises check-and-increment across all connections


class PgDsnBackend:
    """PostgreSQL budget ledger. One short transaction per call, guarded by a
    transaction-scoped advisory lock, so check-and-increment is atomic across
    processes. NOT exercised by the local test-suite (no Postgres here); see
    deploy/verify_postgres.py-style smoke before relying on it."""

    def __init__(self, database_url: str) -> None:
        import psycopg  # type: ignore

        self._psycopg = psycopg
        self.database_url = database_url
        with psycopg.connect(database_url) as conn:
            for stmt in wire.DSN_SCHEMA:
                conn.execute(stmt)

    @staticmethod
    def _now() -> str:
        return datetime.now(timezone.utc).isoformat()

    def clock(self) -> int | None:
        with self._psycopg.connect(self.database_url) as conn:
            row = conn.execute("SELECT tick FROM dsn_clock WHERE id = 1").fetchone()
        return int(row[0]) if row else None

    def observe(self, tick: int) -> None:
        with self._psycopg.connect(self.database_url) as conn:
            conn.execute(
                "INSERT INTO dsn_clock (id, tick, updated_at) VALUES (1, %s, %s) "
                "ON CONFLICT (id) DO UPDATE SET tick = GREATEST(dsn_clock.tick, EXCLUDED.tick), "
                "updated_at = EXCLUDED.updated_at",
                (int(tick), self._now()),
            )

    def try_charge(self, kind: str, tick: int, limit: int, window: int) -> tuple[bool, int]:
        with self._psycopg.connect(self.database_url) as conn:  # commits on clean exit, rolls back on error
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (_ADVISORY_LOCK_KEY,))
            used = conn.execute(
                "SELECT COALESCE(SUM(n), 0) FROM dsn_budget WHERE kind = %s AND tick > %s",
                (kind, tick - window),
            ).fetchone()[0]
            if used >= limit:
                return False, int(used)
            conn.execute(
                "INSERT INTO dsn_budget (kind, tick, n, updated_at) VALUES (%s, %s, 1, %s) "
                "ON CONFLICT (kind, tick) DO UPDATE SET n = dsn_budget.n + 1, updated_at = EXCLUDED.updated_at",
                (kind, tick, self._now()),
            )
            return True, int(used) + 1


def make_budget(settings: Settings, tick_fn: Callable[[], int | None] | None = None) -> wire.DsnBudget:
    """Budget over the ledger DB: Postgres if DATABASE_URL is set, else the SQLite file."""
    backend: Any
    if settings.database_url.startswith(("postgres://", "postgresql://")):
        backend = PgDsnBackend(settings.database_url)
    else:
        backend = wire.SqliteDsnBackend(settings.dsn_budget_db or settings.db_path)
    return wire.DsnBudget(backend, settings.dsn_policy, tick_fn)
