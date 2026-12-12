"""Space Race wire-protocol rules shared by both ground segments.

One source of truth for the client-side rules of /docs/protocol and
/docs/actions, imported by the stdlib client (astrokit/ground_segment) and
the deployed async service (ground-segment/). Pure functions and constants:
no I/O, standard library only.

  * safe-retry policy (ICD section 2)
  * metered full-state budget (issue #2)
  * stream backfill page size
  * action batch limits and idempotency keys
"""
import contextlib
import hashlib
import logging
import os
import re
import sys
import urllib.parse

log = logging.getLogger("astrokit.wire")

# --- safe retry (/docs/protocol 2) ---------------------------------------
# GETs, ws-ticket minting and keyed action batches are retried on these
# statuses / connection resets; unkeyed batches, metered test stands and
# full-state pulls never are.
RETRY_STATUSES = (429, 502, 503, 504)
RETRY_DELAYS_S = (0.35, 0.8, 1.6)


def is_retryable_status(status):
    return int(status) in RETRY_STATUSES


def retry_delay(attempt, retry_after=None, delays=RETRY_DELAYS_S):
    """Seconds to wait before retry number `attempt` (0-based), honouring a
    Retry-After header, or None when the retries are used up."""
    if attempt >= len(delays):
        return None
    wait = float(delays[attempt])
    try:
        return max(wait, float(retry_after)) if retry_after else wait
    except (TypeError, ValueError):
        return wait


# --- stream backfill (/docs/protocol 3.2) --------------------------------
# GET /v1/company/stream accepts limit 1..=1000; the max means the fewest
# round-trips to drain the 16-tick ring after stream_lagged.
STREAM_PAGE_LIMIT_MAX = 1000
BACKFILL_LIMIT = STREAM_PAGE_LIMIT_MAX


def check_stream_limit(limit):
    limit = int(limit)
    if not 1 <= limit <= STREAM_PAGE_LIMIT_MAX:
        raise ValueError("stream page limit must be in 1..%d"
                         % STREAM_PAGE_LIMIT_MAX)
    return limit


# --- metered state pulls (/docs/protocol 3, /docs/skill; issues #2, #16) ---
# GET /v1/company/state (alias /v1/company/telemetry?compact=0) is free once
# per 32 ticks; GET /v1/company/telemetry (compact, the default) is free twice
# per 16 ticks. Every pull beyond that bills DSN overage ($2.5k-$25k full,
# $150-$5k compact). Budgets are persisted in a DB shared by every process.
FULL_STATE_PATH = "/v1/company/state"
TELEMETRY_PATH = "/v1/company/telemetry"
FULL, COMPACT = "full", "compact"
_FALSY = ("0", "false", "no", "off")


def metered_kind(path, query=None):
    """"full" for /v1/company/state or /telemetry?compact=0, "compact" for
    /v1/company/telemetry (compact is its default), else None. compact=0 may
    be in `query` or in the path's own query string."""
    parts = urllib.parse.urlsplit(path)
    clean = parts.path.rstrip("/")
    if clean == FULL_STATE_PATH:
        return FULL
    if clean != TELEMETRY_PATH:
        return None
    merged = dict(urllib.parse.parse_qsl(parts.query))
    merged.update(query or {})
    compact = merged.get("compact")
    if compact is not None and str(compact).strip().lower() in _FALSY:
        return FULL
    return COMPACT


def is_full_state_request(path, query=None):
    return metered_kind(path, query) == FULL


def _env_int(env, name, default):
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = int(str(raw).strip())
    except ValueError:
        raise ValueError("%s must be a non-negative integer, got %r"
                         % (name, raw)) from None
    if val < 0:
        raise ValueError("%s must be >= 0, got %d" % (name, val))
    return val


class DsnPolicy:
    """Free allowance per sliding window of ticks. Defaults are the docs':
    1 full pull per 32 ticks, 2 compact pulls per 16 ticks. Sliding (not
    aligned) windows are the strict reading: they stay inside the allowance
    whichever way the server aligns its own windows."""

    ENV = {"full_limit": "SPACERACE_FULL_PER_WINDOW",
           "full_window": "SPACERACE_FULL_WINDOW_TICKS",
           "compact_limit": "SPACERACE_COMPACT_PER_WINDOW",
           "compact_window": "SPACERACE_COMPACT_WINDOW_TICKS"}

    def __init__(self, full_limit=1, full_window=32, compact_limit=2,
                 compact_window=16):
        self.full_limit, self.full_window = int(full_limit), int(full_window)
        self.compact_limit = int(compact_limit)
        self.compact_window = int(compact_window)
        if min(self.full_limit, self.compact_limit) < 0 or \
                min(self.full_window, self.compact_window) < 1:
            raise ValueError("DSN limits must be >= 0 and windows >= 1 tick")

    @classmethod
    def from_env(cls, env):
        d = cls()
        return cls(**{k: _env_int(env, name, getattr(d, k))
                      for k, name in cls.ENV.items()})

    def for_kind(self, kind):
        if kind == FULL:
            return self.full_limit, self.full_window
        return self.compact_limit, self.compact_window

    def __repr__(self):
        return ("DsnPolicy(full=%d/%dt, compact=%d/%dt)"
                % (self.full_limit, self.full_window, self.compact_limit,
                   self.compact_window))


class StateBudgetExceeded(RuntimeError):
    """A metered pull was refused locally ($0): the window allowance is
    spent. Read cash/inventory from WS /ws/company/stream or the $0 /query
    endpoints instead."""


class BudgetUnavailable(StateBudgetExceeded):
    """Fail closed: the budget could not be verified (tick unknown or the
    shared DB unreachable), so the metered call is refused."""


DSN_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS dsn_budget ("
    "kind TEXT NOT NULL, tick INTEGER NOT NULL, n INTEGER NOT NULL, "
    "updated_at TEXT NOT NULL, PRIMARY KEY (kind, tick))",
    "CREATE TABLE IF NOT EXISTS dsn_clock ("
    "id INTEGER PRIMARY KEY, tick INTEGER NOT NULL, updated_at TEXT NOT NULL)",
)


class SqliteDsnBackend:
    """Shared budget ledger in a SQLite file. A fresh connection per call and
    BEGIN IMMEDIATE make check-and-increment atomic across threads and
    processes (WAL, busy timeout)."""

    def __init__(self, path, timeout_s=5.0):
        if not path:
            raise ValueError("DSN budget DB path is not configured")
        self.path, self.timeout_s = str(path), float(timeout_s)
        with contextlib.closing(self._conn()) as c:
            for stmt in DSN_SCHEMA:
                c.execute(stmt)

    def _conn(self):
        import sqlite3
        c = sqlite3.connect(self.path, timeout=self.timeout_s,
                            isolation_level=None)
        return c

    @staticmethod
    def _now():
        import datetime
        return datetime.datetime.now(datetime.timezone.utc).isoformat()

    def clock(self):
        with contextlib.closing(self._conn()) as c:
            row = c.execute("SELECT tick FROM dsn_clock WHERE id = 1"
                            ).fetchone()
        return int(row[0]) if row else None

    def observe(self, tick):
        with contextlib.closing(self._conn()) as c:
            c.execute(
                "INSERT INTO dsn_clock (id, tick, updated_at) VALUES "
                "(1, ?, ?) ON CONFLICT(id) DO UPDATE SET tick = "
                "MAX(tick, excluded.tick), updated_at = excluded.updated_at",
                (int(tick), self._now()))

    def try_charge(self, kind, tick, limit, window):
        """Atomically: if fewer than `limit` pulls of `kind` were made in
        ticks (tick-window, ...), record one at `tick`. -> (ok, used)."""
        c = self._conn()
        try:
            c.execute("BEGIN IMMEDIATE")
            used = c.execute(
                "SELECT COALESCE(SUM(n), 0) FROM dsn_budget "
                "WHERE kind = ? AND tick > ?", (kind, tick - window)
            ).fetchone()[0]
            if used >= limit:
                c.execute("ROLLBACK")
                return False, int(used)
            c.execute(
                "INSERT INTO dsn_budget (kind, tick, n, updated_at) VALUES "
                "(?, ?, 1, ?) ON CONFLICT(kind, tick) DO UPDATE SET "
                "n = n + 1, updated_at = excluded.updated_at",
                (kind, tick, self._now()))
            c.execute("COMMIT")
            return True, int(used) + 1
        except BaseException:
            try:
                c.execute("ROLLBACK")
            except Exception:  # noqa: BLE001 - no transaction open
                pass
            raise
        finally:
            c.close()


class DsnBudget:
    """charge() before sending any metered pull; counted even if the request
    later errors (it may still be billed). Fails closed."""

    def __init__(self, backend, policy=None, tick_fn=None):
        self.backend = backend
        self.policy = policy or DsnPolicy()
        self.tick_fn = tick_fn        # e.g. latest stream tick; may be None

    def observe_tick(self, tick):
        """Record a server tick seen on a $0 call (whoami/health) so the very
        first metered pull has a clock. Best effort; charge() still fails
        closed without one."""
        try:
            if tick is not None and int(tick) > 0:
                self.backend.observe(int(tick))
        except Exception as exc:  # noqa: BLE001
            log.warning("could not record server tick: %s", exc)

    def current_tick(self):
        ticks = []
        try:
            if self.tick_fn is not None:
                ticks.append(self.tick_fn())
            ticks.append(self.backend.clock())
        except Exception as exc:  # noqa: BLE001
            raise BudgetUnavailable("DSN budget DB unreachable: %s" % exc
                                    ) from exc
        ticks = [int(t) for t in ticks if t is not None and int(t) > 0]
        return max(ticks) if ticks else None

    def charge(self, kind, path=""):
        limit, window = self.policy.for_kind(kind)
        tick = self.current_tick()
        if tick is None:
            log.warning("refusing %s pull %s: current tick unknown", kind,
                        path)
            raise BudgetUnavailable(
                "current tick unknown; call whoami or start the stream "
                "first (metered %s pull refused, $0 spent)" % kind)
        try:
            ok, used = self.backend.try_charge(kind, tick, limit, window)
        except Exception as exc:  # noqa: BLE001
            log.warning("refusing %s pull %s: budget DB error %s", kind,
                        path, exc)
            raise BudgetUnavailable("DSN budget DB error: %s" % exc) from exc
        if not ok:
            log.warning("refusing %s pull %s: %d/%d used in the last %d "
                        "ticks (overage would be billed); use the stream",
                        kind, path, used, limit, window)
            raise StateBudgetExceeded(
                "%s-state allowance spent (%d/%d in the last %d ticks, "
                "tick %d); read from WS /ws/company/stream or /query "
                "instead" % (kind, used, limit, window, tick))
        log.info("%s pull %s charged (%d/%d in the last %d ticks, tick %d)",
                 kind, path, used, limit, window, tick)


# --- actions (/docs/actions 1) -------------------------------------------
MAX_ACTIONS_PER_BATCH = 64
MAX_LAUNCH_TRANSIT_PER_TICK = 4
# ASSUMED: the server does not document a max idempotency_key length
IDEMPOTENCY_KEY_MAX_LEN = 64
_KEY_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
# Credit never raises NEV (debt is subtracted) and costs a 2% fee plus
# interest, so draw_credit is refused unless a human opts in.
ALLOW_CREDIT_ENV = "SPACERACE_ALLOW_CREDIT"


def credit_allowed():
    return os.environ.get(ALLOW_CREDIT_ENV, "").strip() == "1"


def _submitter():
    """module.function of the first caller outside this module, for the log."""
    f = sys._getframe(1)
    while f and f.f_globals.get("__name__") == __name__:
        f = f.f_back
    while f and f.f_code.co_name in ("validate_actions", "submit_actions",
                                     "post_actions", "submit"):
        f = f.f_back or f
        if f.f_back is None:
            break
    return "%s.%s" % (f.f_globals.get("__name__"), f.f_code.co_name) if f else "?"


def validate_actions(actions, max_actions=MAX_ACTIONS_PER_BATCH,
                     max_launch_transit=MAX_LAUNCH_TRANSIT_PER_TICK):
    """List of problems with an action batch (empty when it is valid)."""
    problems = []
    if not isinstance(actions, list) or not actions:
        problems.append("actions must be a non-empty list")
        return problems
    if len(actions) > max_actions:
        problems.append("%d actions > batch cap %d"
                        % (len(actions), max_actions))
    for i, a in enumerate(actions):
        if not isinstance(a, dict) or not a.get("kind"):
            problems.append("action %d has no 'kind'" % i)
    n_launch = sum(1 for a in actions if isinstance(a, dict)
                   and a.get("kind") == "launch_transit")
    if n_launch > max_launch_transit:
        problems.append("%d launch_transit > %d per tick"
                        % (n_launch, max_launch_transit))
    draws = [a for a in actions if isinstance(a, dict)
             and a.get("kind") == "draw_credit"]
    if draws and not credit_allowed():
        log.warning("BLOCKED draw_credit from %s (pid %d): %r; set %s=1 to "
                    "allow", _submitter(), os.getpid(), draws,
                    ALLOW_CREDIT_ENV)
        problems.append("draw_credit is blocked (set %s=1 to allow)"
                        % ALLOW_CREDIT_ENV)
    elif draws:
        log.warning("ALLOWED draw_credit from %s (pid %d): %r", _submitter(),
                    os.getpid(), draws)
    return problems


def idempotency_key(mission_id, step_name, target_tick,
                    max_len=IDEMPOTENCY_KEY_MAX_LEN):
    """Deterministic idempotency_key from (mission_id, step_name,
    target_tick) (hybrid-swarm cookbook). Readable when short; long keys
    keep a readable prefix plus a sha256 suffix so they stay unique."""
    raw = "%s.%s.t%d" % (mission_id, step_name, int(target_tick))
    key = _KEY_SAFE.sub("-", raw)
    if len(key) > max_len or key != raw:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        key = key[:max(1, max_len - 17)] + "-" + digest
    return key


def check_idempotency_key(key, max_len=IDEMPOTENCY_KEY_MAX_LEN):
    """List of problems with a caller-supplied idempotency_key."""
    if not isinstance(key, str) or not key.strip():
        return ["idempotency_key is required and must be non-blank"]
    if len(key) > max_len:
        return ["idempotency_key is %d chars > %d" % (len(key), max_len)]
    return []


# --- action_receipt correlation -------------------------------------------
# The ICD's action_receipt has no idempotency_key or action index
# (/docs/protocol 5.1), so correlation is ASSUMED, in this order:
#   1. exact idempotency_key match if the server ever includes one;
#   2. otherwise some *_id / *_node / *spaceport string value of the
#      dispatched actions appears in the receipt summary or created_id.
def receipt_matches_actions(idempotency_key, actions, receipt):
    """Does `receipt` (an action_receipt `data` dict) answer this batch?"""
    key = receipt.get("idempotency_key")
    if key is not None:
        return key == idempotency_key
    text = "%s %s" % (receipt.get("summary") or "",
                      receipt.get("created_id") or "")
    for a in actions:
        for k, v in a.items():
            if isinstance(v, str) and v and (k.endswith("_id") or
                                             k.endswith("_node") or
                                             k.endswith("spaceport")):
                if v in text:
                    return True
    return False
