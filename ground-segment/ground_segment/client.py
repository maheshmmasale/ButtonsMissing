"""Typed HTTP client for the Space Race simulation API with safe retry semantics."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
from astrokit import wire
from astrokit.wire import (FULL_STATE_PATH, RETRY_DELAYS_S,  # noqa: F401
                           StateBudgetExceeded, is_full_state_request)

from .config import Settings
from .log import log_event




class SpaceRaceAPIError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"HTTP {status_code}: {message}")
        self.status_code = status_code
        self.message = message


class SpaceRaceClient:
    """Async Space Race HTTP client adhering to Wire Protocol Section 2 retry rules."""

    def __init__(self, settings: Settings, http_client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        headers = {
            "Authorization": f"Bearer {settings.spacerace_api_token}",
            "Accept-Encoding": "gzip",
            "X-Spacerace-Source": "daemon",
        }
        self.full_state_budget = wire.FullStateBudget(settings.max_full_state_calls)
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            base_url=settings.spacerace_api_url,
            headers=headers,
            timeout=httpx.Timeout(15.0, connect=10.0),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _with_gate_params(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        merged = dict(params or {})
        if self.settings.spacerace_site_gate and "gate" not in merged:
            merged["gate"] = self.settings.spacerace_site_gate
        return merged

    async def _request_safe(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        allow_retry: bool = True,
    ) -> dict[str, Any]:
        if is_full_state_request(path, params):
            self.full_state_budget.charge(path)
            allow_retry = False  # a retried 5xx may be billed twice
        max_attempts = (len(RETRY_DELAYS_S) + 1) if allow_retry else 1
        last_exc: Exception | None = None

        for attempt in range(max_attempts):
            try:
                resp = await self._client.request(
                    method,
                    path,
                    params=self._with_gate_params(params),
                    json=json_body,
                )
                if resp.status_code == 429 or resp.status_code >= 502:
                    if attempt + 1 < max_attempts:
                        retry_after = float(resp.headers.get("Retry-After") or 0.0)
                        delay = max(retry_after, RETRY_DELAYS_S[attempt])
                        log_event(
                            "http_client",
                            "retrying_http",
                            level="warning",
                            path=path,
                            status=resp.status_code,
                            delay_s=delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                if resp.status_code >= 400:
                    raise SpaceRaceAPIError(resp.status_code, resp.text)
                return resp.json()
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    delay = RETRY_DELAYS_S[attempt]
                    log_event(
                        "http_client",
                        "retrying_transport",
                        level="warning",
                        path=path,
                        error=str(exc),
                        delay_s=delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    @property
    def full_state_calls(self) -> int:
        return self.full_state_budget.used

    async def get_whoami(self) -> dict[str, Any]:
        return await self._request_safe("GET", "/v1/company/whoami", allow_retry=True)

    async def get_catalog(self) -> dict[str, Any]:
        return await self._request_safe("GET", "/v1/catalog", allow_retry=True)

    async def get_cold_recovery_state(self) -> dict[str, Any]:
        """Strictly metered (1 free per 32 ticks): call only on epoch resets. Capped per process, never retried."""
        return await self._request_safe("GET", FULL_STATE_PATH, allow_retry=False)

    async def mint_ws_ticket(self) -> str:
        res = await self._request_safe("POST", "/v1/company/ws-ticket", allow_retry=True)
        return str(res["ticket"])

    async def get_stream_page(self, after_seq: int, limit: int = wire.BACKFILL_LIMIT) -> dict[str, Any]:
        return await self._request_safe(
            "GET",
            "/v1/company/stream",
            params={"after_seq": after_seq, "limit": limit},
            allow_retry=True,
        )

    async def submit_actions(self, idempotency_key: str, actions: list[dict[str, Any]]) -> dict[str, Any]:
        problems = wire.check_idempotency_key(idempotency_key) + wire.validate_actions(actions)
        if problems:
            raise ValueError("Refusing to submit actions: " + "; ".join(problems))
        return await self._request_safe(
            "POST",
            "/v1/company/actions",
            json_body={"idempotency_key": idempotency_key, "actions": actions},
            allow_retry=True,
        )
