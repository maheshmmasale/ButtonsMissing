"""HTTP client for the match server.

Rules baked in (PROTOCOL_ICD):
  * safe retries (0.35s -> 0.8s -> 1.6s) only for GETs, ws-ticket and keyed action batches
  * NEVER retry register / test stands / keyless action batches
  * DSN guard: full-state pulls are blocked unless explicitly allowed (overage costs $2.5k-$25k)
"""
from __future__ import annotations

import time
from typing import Any

import httpx

from .config import Settings, settings as load_settings

RETRY_DELAYS = (0.35, 0.8, 1.6)
RETRY_STATUS = {429, 502, 503, 504}


class DsnGuardError(RuntimeError):
    pass


class SpaceRaceClient:
    def __init__(self, cfg: Settings | None = None, source: str = "daemon", timeout: float = 15.0):
        self.cfg = cfg or load_settings()
        headers = {"Accept-Encoding": "gzip", "X-Spacerace-Source": source}
        if self.cfg.token:
            headers["Authorization"] = f"Bearer {self.cfg.token}"
        self.http = httpx.Client(base_url=self.cfg.api_url, headers=headers, timeout=timeout)
        self._last_full_state_tick: int | None = None

    # ---- low level -------------------------------------------------
    def _request(self, method: str, path: str, *, retry: bool, **kw) -> httpx.Response:
        attempts = len(RETRY_DELAYS) + 1 if retry else 1
        last: Exception | None = None
        for i in range(attempts):
            try:
                r = self.http.request(method, path, **kw)
                if retry and r.status_code in RETRY_STATUS and i < attempts - 1:
                    wait = max(float(r.headers.get("Retry-After", 0) or 0), RETRY_DELAYS[i])
                    time.sleep(wait)
                    continue
                return r
            except (httpx.TransportError,) as exc:
                last = exc
                if i < attempts - 1:
                    time.sleep(RETRY_DELAYS[i])
                    continue
                raise
        raise RuntimeError(f"unreachable: {last}")

    def get(self, path: str, **params) -> Any:
        r = self._request("GET", path, retry=True, params=params or None)
        r.raise_for_status()
        return r.json()

    # ---- $0 endpoints ----------------------------------------------
    def whoami(self) -> dict:
        return self.get("/v1/company/whoami")

    def health(self) -> dict:
        return self.get("/v1/health")

    def catalog(self) -> dict:
        return self.get("/v1/catalog")

    def ws_ticket(self) -> str:
        r = self._request("POST", "/v1/company/ws-ticket", retry=True)
        r.raise_for_status()
        return r.json()["ticket"]

    def stream_page(self, after_seq: int, limit: int = 500) -> dict:
        return self.get("/v1/company/stream", after_seq=after_seq, limit=limit)

    # ---- metered (guarded) -----------------------------------------
    def full_state(self, *, cold_recovery: bool = False) -> dict:
        if not cold_recovery:
            raise DsnGuardError("full state is metered ($2.5k-$25k overage). Read the DB; pass cold_recovery=True only on epoch reset / >16-tick gap.")
        return self.get("/v1/company/state")

    # ---- writes (only the gate/dispatcher may call these) -----------
    def post_actions(self, idempotency_key: str, actions: list[dict]) -> tuple[int, dict]:
        if not idempotency_key:
            raise ValueError("idempotency_key is mandatory")
        if not 1 <= len(actions) <= 64:
            raise ValueError("1..64 actions per batch")
        r = self._request("POST", "/v1/company/actions", retry=True,
                          json={"idempotency_key": idempotency_key, "actions": actions})
        try:
            body = r.json()
        except ValueError:
            body = {"raw": r.text}
        return r.status_code, body

    def test_stand_flight(self, payload: dict) -> tuple[int, dict]:
        """$2,000 per completed run. Never retried."""
        r = self._request("POST", "/v1/company/test-stand/flight", retry=False, json=payload, timeout=120.0)
        return r.status_code, (r.json() if r.content else {})

    def test_stand_autonomy(self, payload: dict) -> tuple[int, dict]:
        """$750 per completed run. Never retried."""
        r = self._request("POST", "/v1/company/test-stand/autonomy", retry=False, json=payload, timeout=120.0)
        return r.status_code, (r.json() if r.content else {})
