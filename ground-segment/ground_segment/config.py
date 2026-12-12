"""Configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from astrokit import wire


def _clean(val: str | None) -> str:
    if not val:
        return ""
    v = val.strip()
    if v.startswith("<") and v.endswith(">"):
        return ""
    return v


@dataclass(frozen=True)
class Settings:
    spacerace_api_url: str
    spacerace_api_token: str
    spacerace_site_gate: str
    database_url: str
    db_path: str
    host: str
    port: int
    control_tick_seconds: float
    internal_api_key: str
    anthropic_api_key: str
    durable_api_key: str
    # Metered state pulls (/docs/protocol 3): per-window allowance persisted in
    # the ledger DB (Postgres in Azure, SQLite locally) and shared by every
    # process; fails closed. See astrokit/astrokit/wire.py.
    dsn_policy: wire.DsnPolicy = field(default_factory=wire.DsnPolicy)
    # SQLite only: "" -> db_path. Point astrokit's SPACERACE_DSN_BUDGET_DB at
    # the same file to share one budget.
    dsn_budget_db: str = ""

    @property
    def ws_base_url(self) -> str:
        if self.spacerace_api_url.startswith("https://"):
            return "wss://" + self.spacerace_api_url[len("https://") :]
        if self.spacerace_api_url.startswith("http://"):
            return "ws://" + self.spacerace_api_url[len("http://") :]
        return self.spacerace_api_url

    @property
    def has_spacerace_credentials(self) -> bool:
        return bool(self.spacerace_api_url and self.spacerace_api_token)

    @property
    def is_postgres(self) -> bool:
        return self.database_url.startswith(("postgres://", "postgresql://"))


def load_settings() -> Settings:
    api_url = _clean(os.getenv("SPACERACE_API_URL")).rstrip("/")
    return Settings(
        spacerace_api_url=api_url,
        spacerace_api_token=_clean(os.getenv("SPACERACE_API_TOKEN")),
        spacerace_site_gate=_clean(os.getenv("SPACERACE_SITE_GATE")),
        database_url=_clean(os.getenv("DATABASE_URL")),
        db_path=_clean(os.getenv("DB_PATH")) or "./data/ground_segment.db",
        host=_clean(os.getenv("HOST")) or "0.0.0.0",
        port=int(_clean(os.getenv("PORT")) or "8080"),
        control_tick_seconds=float(_clean(os.getenv("CONTROL_TICK_SECONDS")) or "1.0"),
        internal_api_key=_clean(os.getenv("INTERNAL_API_KEY")),
        anthropic_api_key=_clean(os.getenv("ANTHROPIC_API_KEY")),
        durable_api_key=_clean(os.getenv("DURABLE_API_KEY")),
        dsn_policy=wire.DsnPolicy.from_env({k: _clean(v) for k, v in os.environ.items()}),
        dsn_budget_db=_clean(os.getenv("SPACERACE_DSN_BUDGET_DB")),
    )
