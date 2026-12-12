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
import hashlib
import logging
import re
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


# --- metered full-state pulls (/docs/protocol 3, issue #2) ---------------
# GET /v1/company/state (alias /v1/company/telemetry?compact=0) is free once
# per 32 ticks; each pull beyond that bills $2.5k-$25k DSN overage.
FULL_STATE_PATH = "/v1/company/state"
TELEMETRY_PATH = "/v1/company/telemetry"
FULL_STATE_ENV = "SPACERACE_MAX_FULL_STATE"
DEFAULT_MAX_FULL_STATE_CALLS = 1
_FALSY = ("0", "false", "no", "off")


def is_full_state_request(path, query=None):
    """True for the $2.5k-$25k metered snapshot: /v1/company/state, or
    /v1/company/telemetry with compact=0 in `query` or in the path's own
    query string."""
    parts = urllib.parse.urlsplit(path)
    clean = parts.path.rstrip("/")
    if clean == FULL_STATE_PATH:
        return True
    if clean != TELEMETRY_PATH:
        return False
    merged = dict(urllib.parse.parse_qsl(parts.query))
    merged.update(query or {})
    compact = merged.get("compact")
    return compact is not None and str(compact).strip().lower() in _FALSY


def parse_max_full_state_calls(value):
    """Env value -> non-negative int cap; blank means the default."""
    if value is None or str(value).strip() == "":
        return DEFAULT_MAX_FULL_STATE_CALLS
    try:
        cap = int(str(value).strip())
    except ValueError:
        raise ValueError("%s must be a non-negative integer, got %r"
                         % (FULL_STATE_ENV, value)) from None
    if cap < 0:
        raise ValueError("%s must be >= 0, got %d" % (FULL_STATE_ENV, cap))
    return cap


class StateBudgetExceeded(RuntimeError):
    """A full-state pull was refused locally ($0): the per-process cap is
    spent. Read cash/inventory from WS /ws/company/stream instead."""


class FullStateBudget:
    """Per-process counter for metered full-state pulls. charge() before
    sending: a request that errors may still be billed, so it counts."""

    def __init__(self, cap=DEFAULT_MAX_FULL_STATE_CALLS):
        if int(cap) < 0:
            raise ValueError("max full-state calls must be >= 0")
        self.cap = int(cap)
        self.used = 0

    def charge(self, path):
        if self.used >= self.cap:
            log.warning("refusing full-state pull %s: %d/%d used this "
                        "session (overage $2.5k-$25k each); use the stream",
                        path, self.used, self.cap)
            raise StateBudgetExceeded(
                "full-state pull cap reached (%d/%d); read cash/inventory "
                "from WS /ws/company/stream or raise %s"
                % (self.used, self.cap, FULL_STATE_ENV))
        self.used += 1
        log.info("full-state pull %s (%d/%d this session)", path, self.used,
                 self.cap)


# --- actions (/docs/actions 1) -------------------------------------------
MAX_ACTIONS_PER_BATCH = 64
MAX_LAUNCH_TRANSIT_PER_TICK = 4
# ASSUMED: the server does not document a max idempotency_key length
IDEMPOTENCY_KEY_MAX_LEN = 64
_KEY_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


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
