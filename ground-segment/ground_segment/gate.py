"""The one seam through which actions reach the simulator.

The control loop is the only code that POSTs /v1/company/actions, and it does
so exclusively through an ActionGate. The single-writer gate (#6) can wrap or
replace the default DirectGate (budget checks, human approval, kill switch)
without touching missions or the loop.
"""

from __future__ import annotations

from typing import Any, Protocol

from .client import SpaceRaceClient


class ActionGate(Protocol):
    async def submit(self, idempotency_key: str, actions: list[dict[str, Any]]) -> dict[str, Any]:
        """Send one keyed batch. Returns {queued, deduplicated, ...}; raises on rejection."""
        ...


class DirectGate:
    """Pass-through gate: validated, keyed, retried POST via SpaceRaceClient."""

    def __init__(self, client: SpaceRaceClient) -> None:
        self.client = client

    async def submit(self, idempotency_key: str, actions: list[dict[str, Any]]) -> dict[str, Any]:
        return await self.client.submit_actions(idempotency_key=idempotency_key, actions=actions)
