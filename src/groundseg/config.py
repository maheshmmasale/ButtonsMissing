"""Environment configuration. Secrets come only from the environment, never from files in git."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Settings:
    api_url: str = field(default_factory=lambda: os.environ.get("SPACERACE_API_URL", "https://space-race.durableintel.com").rstrip("/"))
    token: str = field(default_factory=lambda: os.environ.get("SPACERACE_API_TOKEN", ""))
    db_path: str = field(default_factory=lambda: os.environ.get("GS_DB_PATH", "ground_segment.db"))
    gate_mode: str = field(default_factory=lambda: os.environ.get("GATE_MODE", "dry_run"))
    idem_prefix: str = field(default_factory=lambda: os.environ.get("TEAM_IDEMPOTENCY_PREFIX", "bm"))

    @property
    def ws_url(self) -> str:
        return self.api_url.replace("https://", "wss://").replace("http://", "ws://")

    def require_token(self) -> str:
        if not self.token.startswith("sr-"):
            raise SystemExit("SPACERACE_API_TOKEN is not set (expected sr-...). Export it; never commit it.")
        return self.token


def settings() -> Settings:
    return Settings()
