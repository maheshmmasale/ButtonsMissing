"""Typed HTTP client for the Space Race simulation API with safe retry semantics."""

from __future__ import annotations

import asyncio
from typing import Any, Callable

import httpx
from astrokit import wire
from astrokit.wire import (FULL_STATE_PATH, RETRY_DELAYS_S,  # noqa: F401
                           BudgetUnavailable, StateBudgetExceeded, is_full_state_request)

from .config import Settings
from .dsn_budget import make_budget
from .log import log_event




class SpaceRaceAPIError(RuntimeError):
    def __init__(self, status_code: int, message: str, retry_after: str | None = None) -> None:
        super().__init__(f"HTTP {status_code}: {message}")
        self.status_code = status_code
        self.retry_after = retry_after
        self.message = message


class SpaceRaceClient:
    """Async Space Race HTTP client adhering to Wire Protocol Section 2 retry rules."""

    def __init__(
        self,
        settings: Settings,
        http_client: httpx.AsyncClient | None = None,
        budget: wire.DsnBudget | None = None,
        tick_fn: Callable[[], int | None] | None = None,
    ) -> None:
        self.settings = settings
        self.writer = None
        self.tick_fn = tick_fn  # newest stream tick (e.g. from the ledger cursor)
        self._budget = budget
        headers = {
            "Authorization": f"Bearer {settings.spacerace_api_token}",
            "Accept-Encoding": "gzip",
            "X-Spacerace-Source": "daemon",
        }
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
        kind = wire.metered_kind(path, params)
        if kind is not None:
            await self._charge(kind, path)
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
                if wire.is_retryable_status(resp.status_code):
                    delay = wire.retry_delay(attempt, resp.headers.get("Retry-After")) if allow_retry else None
                    if delay is not None:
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
                    raise SpaceRaceAPIError(resp.status_code, resp.text, resp.headers.get("Retry-After"))
                return resp.json()
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    delay = wire.retry_delay(attempt) or 0.0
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

    def _get_budget(self) -> wire.DsnBudget:
        if self._budget is None:
            self._budget = make_budget(self.settings, lambda: self.tick_fn() if self.tick_fn else None)
        return self._budget

    async def _charge(self, kind: str, path: str) -> None:
        """Charge the shared per-window allowance BEFORE sending; fail closed. DB calls run off-loop."""
        try:
            budget = await asyncio.to_thread(self._get_budget)
        except Exception as exc:  # DB unreachable / not configured
            raise BudgetUnavailable(f"DSN budget DB unavailable: {exc}") from exc
        await asyncio.to_thread(budget.charge, kind, path)

    async def _observe_tick(self, resp: dict[str, Any]) -> dict[str, Any]:
        """Remember the server tick from a $0 reply so the first metered pull has a clock (best effort)."""
        tick = resp.get("tick") if isinstance(resp, dict) else None
        if tick is not None:
            try:
                budget = await asyncio.to_thread(self._get_budget)
                await asyncio.to_thread(budget.observe_tick, tick)
            except Exception as exc:
                log_event("http_client", "tick_not_recorded", level="warning", error=str(exc))
        return resp

    async def get_whoami(self) -> dict[str, Any]:
        return await self._observe_tick(await self._request_safe("GET", "/v1/company/whoami", allow_retry=True))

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
        if self.writer is None and httpx.URL(self.settings.spacerace_api_url).host not in {"127.0.0.1","::1"}:
            raise RuntimeError("Remote dispatch requires a writer lease")
        if self.writer and not self.writer.valid():
            raise RuntimeError("Lost writer lease")
        return await self._request_safe(
            "POST",
            "/v1/company/actions",
            json_body={"idempotency_key": idempotency_key, "actions": actions},
            # Re-enter the gate on the next tick, including for a newly pressed stop.
            allow_retry=False,
        )
