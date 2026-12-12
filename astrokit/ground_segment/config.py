"""Runtime configuration, read from environment variables.

Nothing secret is ever hard-coded: the team token comes from
SPACERACE_API_TOKEN (the variable name used by /docs/protocol 4.2 and the
stream-ingestor cookbook) and is masked in repr().

Documented values (doc source in brackets) are defaults; values the docs do
not pin down are marked ASSUMED and are overridable.
"""
import dataclasses
import os
import urllib.parse

from astrokit import wire

DEFAULT_BASE_URL = "https://mntnview-hack.durableintel.com"


def _env_float(name, default):
    v = os.environ.get(name)
    return float(v) if v not in (None, "") else default


def _env_int(name, default):
    v = os.environ.get(name)
    return int(v) if v not in (None, "") else default


def _env_bool(name, default):
    v = os.environ.get(name)
    if v in (None, ""):
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclasses.dataclass
class Config:
    # --- transport -------------------------------------------------------
    base_url: str = DEFAULT_BASE_URL        # SPACERACE_API_URL
    token: str = dataclasses.field(default="", repr=False)  # SPACERACE_API_TOKEN
    # "bearer" -> Authorization: Bearer sr-... ; "x-api-key" -> X-API-Key
    # (both accepted, /docs/protocol 1.1)
    auth_scheme: str = "bearer"
    # X-Spacerace-Source: custom | daemon | mcp (/docs/protocol 1.1)
    source: str = "custom"
    http_timeout_s: float = 15.0
    # Safe-retry backoff on 429/502/503/504/reset (/docs/protocol 2)
    http_retry_delays_s: tuple = wire.RETRY_DELAYS_S
    use_env_proxy: bool = True

    # --- storage ---------------------------------------------------------
    db_path: str = "ground_segment.db"       # SPACERACE_DB
    catalog_cache_path: str = ".cache/spacerace_catalog.json"
    # Catalog is static per match; None = never expire (refresh=True forces)
    catalog_max_age_s: float = None

    # --- stream ingestor -------------------------------------------------
    # Reconnect backoff 0.5 -> 1 -> 2 -> 5 s, capped (/docs/protocol 4.1)
    ws_backoff_s: tuple = (0.5, 1.0, 2.0, 5.0)
    backfill_limit: int = wire.BACKFILL_LIMIT  # 1..=1000 (/docs/protocol 3.2)
    # ASSUMED: seq is contiguous per (company, epoch); a jump triggers an
    # HTTP backfill. Set False if the server turns out to skip seqs.
    backfill_on_seq_gap: bool = True
    # Client keepalive pings (ASSUMED; the server pings us, we always pong)
    ws_ping_interval_s: float = 20.0
    ws_ping_timeout_s: float = 20.0
    ws_max_message_bytes: int = 64 * 1024 * 1024
    # Cold-recovery after epoch reset / eviction gap. "off" (default, $0),
    # "compact" (GET /v1/company/telemetry, 2 free / 16 ticks) or "full"
    # (GET /v1/company/state, 1 free / 32 ticks, then metered $2.5k-$25k).
    cold_resync: str = "off"
    # Metered state pulls (/docs/protocol 3): free allowance per window of
    # ticks, persisted in a SQLite ledger shared by every process (and by
    # ground-segment when it points at the same file). Fail closed.
    dsn_policy: wire.DsnPolicy = dataclasses.field(
        default_factory=wire.DsnPolicy)
    # "" -> use db_path. Set SPACERACE_DSN_BUDGET_DB to the same file in both
    # packages to share one budget.
    dsn_budget_db: str = ""

    # Single-writer rule: the deployed ground-segment/ service (ActionGate) is
    # the only thing that POSTs /v1/company/actions. This sync client refuses
    # live action POSTs unless explicitly opted in (SPACERACE_ALLOW_LEGACY_WRITER=1);
    # dry runs never POST at all.
    allow_legacy_writer: bool = False

    # --- daemon ----------------------------------------------------------
    tick_period_s: float = 1.0               # ~1 s/tick (SKILL.md)
    home_spaceport_id: str = ""              # SPACERACE_HOME_SPACEPORT
    # ASSUMED: server does not document a max idempotency_key length
    idempotency_key_max_len: int = wire.IDEMPOTENCY_KEY_MAX_LEN
    max_actions_per_batch: int = wire.MAX_ACTIONS_PER_BATCH  # /docs/actions 1
    max_launch_transit_per_tick: int = wire.MAX_LAUNCH_TRANSIT_PER_TICK  # /docs/actions 1

    def __post_init__(self):
        self.base_url = self.base_url.rstrip("/")
        if self.auth_scheme not in ("bearer", "x-api-key"):
            raise ValueError("auth_scheme must be 'bearer' or 'x-api-key'")
        if self.cold_resync not in ("off", "compact", "full"):
            raise ValueError("cold_resync must be off|compact|full")
        wire.check_stream_limit(self.backfill_limit)

    @classmethod
    def from_env(cls, **overrides):
        kw = dict(
            base_url=os.environ.get("SPACERACE_API_URL") or DEFAULT_BASE_URL,
            token=os.environ.get("SPACERACE_API_TOKEN", ""),
            auth_scheme=os.environ.get("SPACERACE_AUTH_SCHEME", "bearer"),
            source=os.environ.get("SPACERACE_SOURCE", "custom"),
            db_path=os.environ.get("SPACERACE_DB", "ground_segment.db"),
            catalog_cache_path=os.environ.get(
                "SPACERACE_CATALOG_CACHE", ".cache/spacerace_catalog.json"),
            http_timeout_s=_env_float("SPACERACE_HTTP_TIMEOUT", 15.0),
            backfill_on_seq_gap=_env_bool("SPACERACE_BACKFILL_ON_GAP", True),
            cold_resync=os.environ.get("SPACERACE_COLD_RESYNC", "off"),
            allow_legacy_writer=_env_bool("SPACERACE_ALLOW_LEGACY_WRITER", False),
            dsn_policy=wire.DsnPolicy.from_env(os.environ),
            dsn_budget_db=os.environ.get("SPACERACE_DSN_BUDGET_DB", ""),
            tick_period_s=_env_float("SPACERACE_TICK_PERIOD", 1.0),
            home_spaceport_id=os.environ.get("SPACERACE_HOME_SPACEPORT", ""),
            idempotency_key_max_len=_env_int("SPACERACE_IDEM_KEY_MAX_LEN", 64),
        )
        kw.update(overrides)
        return cls(**kw)

    # --- derived ---------------------------------------------------------
    @property
    def ws_base_url(self):
        """wss:// for https://, ws:// for http:// (/docs/protocol header)."""
        u = urllib.parse.urlsplit(self.base_url)
        scheme = {"https": "wss", "http": "ws"}.get(u.scheme, u.scheme)
        return urllib.parse.urlunsplit((scheme, u.netloc, u.path, "", ""))

    def auth_headers(self):
        if not self.token:
            return {}
        if self.auth_scheme == "x-api-key":
            return {"X-API-Key": self.token}
        return {"Authorization": "Bearer " + self.token}

    def redacted(self):
        d = dataclasses.asdict(self)
        d["token"] = (self.token[:3] + "***") if self.token else ""
        return d
