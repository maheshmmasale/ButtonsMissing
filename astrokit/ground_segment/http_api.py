"""Thin REST client for the Space Race API (urllib only).

Endpoints, headers and fields are from /docs/protocol (ICD), /docs/actions
and /docs/flight-vm. Retry policy follows ICD section 2: GETs, ws-ticket
minting and keyed action batches are retried on 429/502/503/504/connection
reset with 0.35 -> 0.8 -> 1.6 s backoff (Retry-After honoured); unkeyed
action batches, the metered test stands and full-state pulls are NEVER
retried. Full-state pulls are also capped per process
(Config.max_full_state_calls) so no loop can drain cash on DSN overage.
"""
import gzip
import http.client
import importlib.util
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import Config

log = logging.getLogger("ground_segment.http")

PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LINT_VM_PATH = os.path.join(PACKAGE_ROOT, "tools", "lint_vm.py")

RETRY_STATUSES = (429, 502, 503, 504)
FLIGHT_PHASES = ("ascent", "booster_landing", "powered_descent",
                 "atmospheric_reentry", "orbital_docking")
FLIGHT_STAND_FEE_USD = 2000
FULL_STATE_PATH = "/v1/company/state"
TELEMETRY_PATH = "/v1/company/telemetry"


def is_full_state_request(path, query=None):
    """True for the $2.5k-$25k metered full snapshot: /v1/company/state or
    its alias /v1/company/telemetry?compact=0 (/docs/protocol 3)."""
    path = urllib.parse.urlsplit(path).path.rstrip("/")
    if path == FULL_STATE_PATH:
        return True
    if path == TELEMETRY_PATH and query:
        compact = query.get("compact")
        return compact is not None and str(compact).strip().lower() in (
            "0", "false", "no", "off")
    return False


class ApiError(Exception):
    def __init__(self, status, body, method="", path=""):
        self.status = status
        self.body = body
        self.error = body.get("error") if isinstance(body, dict) else None
        super().__init__("%s %s -> HTTP %s %s" % (method, path, status,
                                                  str(body)[:300]))


class PreflightError(ValueError):
    """Raised by local checks *before* any request is sent ($0 spent)."""

    def __init__(self, message, problems=()):
        super().__init__(message + ("".join("\n  - " + p for p in problems)
                                    if problems else ""))
        self.problems = list(problems)


class StateBudgetExceeded(PreflightError):
    """A full-state pull was refused locally: the per-process cap
    (Config.max_full_state_calls) is spent. Read the stream instead."""


_lint_mod = None


def load_lint_vm(path=LINT_VM_PATH):
    """Import tools/lint_vm.py (relative to the package root) by path."""
    global _lint_mod
    if _lint_mod is None or path != LINT_VM_PATH:
        spec = importlib.util.spec_from_file_location("gs_lint_vm", path)
        if spec is None or spec.loader is None:
            raise ImportError("cannot load VM linter from %s" % path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if path != LINT_VM_PATH:
            return mod
        _lint_mod = mod
    return _lint_mod


def azimuth_in_corridor(az, lo, hi):
    """Literal check of the documented [min_azimuth_deg, max_azimuth_deg]
    corridor. If max < min the corridor is taken to wrap through north
    (ASSUMED; the docs only say [min, max])."""
    az, lo, hi = float(az), float(lo), float(hi)
    if az != az:
        return False
    if lo <= hi:
        return lo <= az <= hi
    return az >= lo or az <= hi


def find_spaceport(catalog_or_list, spaceport_id):
    """Spaceport record from GET /v1/catalog .earth_spaceports[] (or a list /
    dict of such records) by id."""
    if catalog_or_list is None:
        return None
    src = catalog_or_list
    if isinstance(src, dict) and "earth_spaceports" in src:
        src = src["earth_spaceports"]
    if isinstance(src, dict):
        return src.get(spaceport_id)
    for sp in src or []:
        if isinstance(sp, dict) and sp.get("id") == spaceport_id:
            return sp
    return None


class SpaceRaceAPI:
    def __init__(self, config=None):
        self.config = config or Config.from_env()
        handlers = []
        if not self.config.use_env_proxy:
            handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)
        self.sleep = time.sleep
        self.full_state_calls = 0

    # ---------------------------------------------------------- transport
    def _url(self, path, query=None):
        url = self.config.base_url + path
        if query:
            q = {k: v for k, v in query.items() if v is not None}
            if q:
                url += "?" + urllib.parse.urlencode(q)
        return url

    def _headers(self, extra=None, has_body=False):
        h = {"Accept": "application/json", "Accept-Encoding": "gzip",
             "User-Agent": "ground-segment/1.0",
             "X-Spacerace-Source": self.config.source}
        h.update(self.config.auth_headers())
        if has_body:
            h["Content-Type"] = "application/json"
        if extra:
            h.update(extra)
        return h

    @staticmethod
    def _decode(raw, encoding):
        if encoding and "gzip" in encoding.lower():
            raw = gzip.decompress(raw)
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {"raw": raw.decode("utf-8", "replace")}

    def request(self, method, path, query=None, body=None, retry=None,
                headers=None):
        """Returns decoded JSON. Raises ApiError on non-2xx. `retry`
        defaults to True for GET and False otherwise."""
        if retry is None:
            retry = method == "GET"
        if is_full_state_request(path, query):
            self._charge_full_state(path)
            retry = False   # a retried 5xx may be billed twice
        data = json.dumps(body).encode("utf-8") if body is not None else None
        url = self._url(path, query)
        delays = list(self.config.http_retry_delays_s) if retry else []
        attempt = 0
        while True:
            req = urllib.request.Request(
                url, data=data, method=method,
                headers=self._headers(headers, data is not None))
            try:
                with self._opener.open(
                        req, timeout=self.config.http_timeout_s) as resp:
                    return self._decode(resp.read(),
                                        resp.headers.get("Content-Encoding"))
            except urllib.error.HTTPError as exc:
                payload = self._decode(exc.read() or b"",
                                       exc.headers.get("Content-Encoding"))
                if exc.code in RETRY_STATUSES and attempt < len(delays):
                    wait = delays[attempt]
                    ra = exc.headers.get("Retry-After")
                    try:
                        wait = max(wait, float(ra)) if ra else wait
                    except ValueError:
                        pass
                    log.warning("%s %s -> %s, retry in %.2fs", method, path,
                                exc.code, wait)
                    attempt += 1
                    self.sleep(wait)
                    continue
                raise ApiError(exc.code, payload, method, path) from None
            except (urllib.error.URLError, ConnectionError,
                    http.client.RemoteDisconnected, TimeoutError) as exc:
                if attempt < len(delays):
                    log.warning("%s %s transport error %s, retry in %.2fs",
                                method, path, exc, delays[attempt])
                    self.sleep(delays[attempt])
                    attempt += 1
                    continue
                raise

    def _charge_full_state(self, path):
        cap = self.config.max_full_state_calls
        if self.full_state_calls >= cap:
            log.warning("refusing full-state pull %s: %d/%d used this "
                        "session (overage $2.5k-$25k each); use the stream",
                        path, self.full_state_calls, cap)
            raise StateBudgetExceeded(
                "full-state pull cap reached (%d/%d); read cash/inventory "
                "from WS /ws/company/stream or raise "
                "SPACERACE_MAX_FULL_STATE" % (self.full_state_calls, cap))
        # counted before sending: a request that errors may still be billed
        self.full_state_calls += 1
        log.info("full-state pull %s (%d/%d this session)", path,
                 self.full_state_calls, cap)

    # -------------------------------------------------- public / discovery
    def health(self):
        """GET /v1/health -> {status, world_id, tick, tick_ms, ...}."""
        return self.request("GET", "/v1/health")

    def event(self):
        """GET /v1/event -> match metadata (retention_window_ticks, ...)."""
        return self.request("GET", "/v1/event")

    def whoami(self):
        return self.request("GET", "/v1/company/whoami")

    def catalog(self, refresh=False, offline=False):
        """GET /v1/catalog, cached on disk at config.catalog_cache_path.
        offline=True never touches the network (returns None if uncached)."""
        path = self.config.catalog_cache_path
        if not refresh and os.path.exists(path):
            age = time.time() - os.path.getmtime(path)
            max_age = self.config.catalog_max_age_s
            if max_age is None or age <= max_age or offline:
                with open(path, encoding="utf-8") as fh:
                    return json.load(fh)
        if offline:
            return None
        cat = self.request("GET", "/v1/catalog")
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cat, fh)
        os.replace(tmp, path)
        return cat

    # ------------------------------------------------------- streaming
    def mint_ws_ticket(self):
        """POST /v1/company/ws-ticket -> {ok, ticket: "wst-...",
        expires_in_seconds: 60, scope}. Safe to retry (ICD 2)."""
        return self.request("POST", "/v1/company/ws-ticket", retry=True)

    def stream_page(self, after_seq, limit=None):
        """GET /v1/company/stream?after_seq=N&limit=L (ICD 3.2)."""
        return self.request("GET", "/v1/company/stream", query={
            "after_seq": int(after_seq),
            "limit": int(limit or self.config.backfill_limit)})

    def iter_stream_pages(self, after_seq, limit=None, max_pages=10000):
        """Yield pages, advancing after_seq to the page's max seq, while
        has_more is true."""
        cursor = int(after_seq)
        for _ in range(max_pages):
            page = self.stream_page(cursor, limit)
            yield cursor, page
            seqs = [int(p["seq"]) for p in page.get("packets") or []]
            if not page.get("has_more") or not seqs:
                return
            cursor = max(cursor, max(seqs))

    def company_events(self, since_tick):
        return self.request("GET", "/v1/company/events",
                            query={"since_tick": int(since_tick)})

    def cold_snapshot(self, mode="compact"):
        """Cold-recovery resync (METERED beyond free quota, ICD 3.2):
        compact -> GET /v1/company/telemetry, full -> GET /v1/company/state."""
        if mode == "full":
            return "/v1/company/state", self.request("GET",
                                                     "/v1/company/state")
        return "/v1/company/telemetry", self.request(
            "GET", "/v1/company/telemetry")

    # --------------------------------------------------------- actions
    def validate_actions(self, actions):
        problems = []
        if not isinstance(actions, list) or not actions:
            problems.append("actions must be a non-empty list")
            return problems
        if len(actions) > self.config.max_actions_per_batch:
            problems.append("%d actions > batch cap %d" % (
                len(actions), self.config.max_actions_per_batch))
        for i, a in enumerate(actions):
            if not isinstance(a, dict) or not a.get("kind"):
                problems.append("action %d has no 'kind'" % i)
        n_launch = sum(1 for a in actions if isinstance(a, dict)
                       and a.get("kind") == "launch_transit")
        if n_launch > self.config.max_launch_transit_per_tick:
            problems.append("%d launch_transit > %d per tick" % (
                n_launch, self.config.max_launch_transit_per_tick))
        return problems

    def post_actions(self, actions, idempotency_key, allow_unkeyed=False):
        """POST /v1/company/actions {"actions": [...], "idempotency_key"}.
        Returns {ok, company_id, queued, deduplicated}. HTTP 200 means
        *queued*; confirm via the action_receipt stream packet."""
        problems = self.validate_actions(actions)
        if not idempotency_key and not allow_unkeyed:
            problems.append("idempotency_key is required (pass "
                            "allow_unkeyed=True to send without one; such "
                            "requests are never retried)")
        if problems:
            raise PreflightError("refusing to POST actions", problems)
        body = {"actions": actions}
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        return self.request("POST", "/v1/company/actions", body=body,
                            retry=bool(idempotency_key))

    # ------------------------------------------------ HITL flight stand
    def resolve_stand_spaceport(self, body_node_id=None, spaceport_id=None):
        """Spaceport whose corridor applies on the flight stand:
        spaceport_id overrides body_node_id; "earth" (default) resolves to
        the home spaceport (/docs/flight-vm 4.1)."""
        if spaceport_id:
            return spaceport_id
        if body_node_id in (None, "", "earth"):
            return self.config.home_spaceport_id or None
        if str(body_node_id).startswith("earth_"):
            return body_node_id
        return None

    def preflight_flight_stand(self, body, spaceports=None):
        """All local checks for POST /v1/company/test-stand/flight. Returns
        the cleaned body; raises PreflightError. Never touches the network
        unless the catalog is uncached *and* needed for a corridor check."""
        problems = []
        phase = body.get("phase")
        if phase not in FLIGHT_PHASES:
            problems.append("phase must be one of %s" % (FLIGHT_PHASES,))
        if not body.get("blueprint_id"):
            problems.append("blueprint_id is required")
        script = body.get("script")
        booster = body.get("booster_script")
        if not (script or body.get("program_id")):
            if not (phase == "booster_landing"
                    and (booster or body.get("booster_program_id"))):
                problems.append("script or program_id is required")
        if script and body.get("program_id"):
            problems.append("send either script or program_id, not both")
        pm = body.get("payload_mass_t")
        if pm is not None and not 0.0 <= float(pm) <= 10000.0:
            problems.append("payload_mass_t must be in 0..10000")
        es = body.get("entry_speed_ms")
        if es is not None and not 100.0 <= float(es) <= 30000.0:
            problems.append("entry_speed_ms must be in 100..30000")
        fpa = body.get("entry_fpa_deg")
        if fpa is not None and not -89.0 <= float(fpa) <= -0.1:
            problems.append("entry_fpa_deg must be in -89..-0.1")
        if problems:
            raise PreflightError("flight stand request invalid", problems)

        # 1. local VM lint (the docs' compile errors cost $0 server-side
        # too, but we never want to find out on the metered stand)
        lint = load_lint_vm()
        for field in ("script", "booster_script"):
            src = body.get(field)
            if src is None:
                continue
            if not isinstance(src, str):
                problems.append("%s must be source text" % field)
                continue
            errs, _warns = lint.lint(src, "step", field)
            problems.extend("%s %s" % (field, e) for e in errs)
        if problems:
            raise PreflightError("VM lint failed; not spending $%d"
                                 % FLIGHT_STAND_FEE_USD, problems)

        # 2. range-safety corridor
        az = body.get("launch_azimuth_deg")
        if phase == "ascent" and az is None:
            raise PreflightError(
                "ascent without launch_azimuth_deg: pass one inside the "
                "spaceport corridor (the server's default is undocumented)")
        if az is not None:
            sp_id = self.resolve_stand_spaceport(
                body.get("body_node_id"), body.get("spaceport_id"))
            if not sp_id:
                raise PreflightError(
                    "cannot resolve the launch spaceport for the corridor "
                    "check: pass spaceport_id or set SPACERACE_HOME_SPACEPORT")
            src = spaceports if spaceports is not None else self.catalog()
            sp = find_spaceport(src, sp_id)
            if sp is None or sp.get("min_azimuth_deg") is None or \
                    sp.get("max_azimuth_deg") is None:
                raise PreflightError("spaceport %r (or its azimuth corridor) "
                                     "not found in the catalog" % sp_id)
            lo, hi = sp["min_azimuth_deg"], sp["max_azimuth_deg"]
            if not azimuth_in_corridor(az, lo, hi):
                raise PreflightError(
                    "launch_azimuth_deg %r outside %s corridor [%s, %s]"
                    % (az, sp_id, lo, hi))
        return body

    def test_stand_flight(self, blueprint_id, phase, script=None,
                          program_id=None, spaceports=None, **fields):
        """POST /v1/company/test-stand/flight ($2,000/run). Refuses to send
        if local lint or the corridor check fails. NEVER retried (ICD 2)."""
        body = {"blueprint_id": blueprint_id, "phase": phase,
                "script": script, "program_id": program_id}
        body.update(fields)
        body = {k: v for k, v in body.items() if v is not None}
        self.preflight_flight_stand(body, spaceports=spaceports)
        return self.request("POST", "/v1/company/test-stand/flight",
                            body=body, retry=False)


def _main(argv):
    """python3 -m ground_segment.http_api health|event|catalog|whoami"""
    logging.basicConfig(level=logging.INFO)
    api = SpaceRaceAPI()
    cmd = argv[0] if argv else "health"
    fn = {"health": api.health, "event": api.event, "whoami": api.whoami,
          "catalog": lambda: {"cached_at": api.config.catalog_cache_path,
                              "keys": sorted(api.catalog())}}.get(cmd)
    if fn is None:
        print(_main.__doc__)
        return 2
    print(json.dumps(fn(), indent=2)[:4000])
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
