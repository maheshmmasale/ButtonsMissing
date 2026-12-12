"""Deterministic 1-second control loop for weather-gated, tick-gated, and pass-gated action batches."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from .client import SpaceRaceAPIError, SpaceRaceClient
from .config import Settings
from .db import GroundStore
from .gate import ActionGate, DirectGate, allow_dispatch, fresh_pulse
from .log import log_event
from .missions import MissionEngine

WEATHER_MAX_AGE_S = 30


@dataclass
class ControlLoopRuntimeState:
    active: bool = False
    iterations: int = 0
    dispatched_batches: int = 0
    held_batches_last_tick: int = 0
    last_error: str = ""


class ControlLoop:
    """Fast 1 s actuation loop decoupled from slower Claude / Durable strategic agents."""

    def __init__(
        self,
        settings: Settings,
        store: GroundStore,
        client: SpaceRaceClient,
        runtime: ControlLoopRuntimeState | None = None,
        gate: ActionGate | None = None,
        missions: MissionEngine | None = None,
    ) -> None:
        self.swarm_live = False
        self.writer = None
        self.settings = settings
        self.store = store
        self.client = client
        self.runtime = runtime or ControlLoopRuntimeState()
        # The ONLY path that sends actions to the sim; #6's single-writer gate wraps this.
        self.gate: ActionGate = gate or DirectGate(client)
        self.missions = missions or MissionEngine(store)

    def mission_dispatch_hold(self, directive: dict[str, Any]) -> str:
        """Re-check a payload mission's launch preconditions at dispatch time (fresh telemetry + ledger)."""
        if not any(a.get("kind") == "launch_transit" for a in directive.get("actions") or []):
            return ""
        m = self.missions.get_mission(str(directive.get("mission_id") or ""))
        if not m or m["spec"].get("name") != "orbit-payload":
            return ""
        from .orbit_mission import check_payload_preconditions

        pulse = fresh_pulse(self.store, self.store.get_cursor()["stream_epoch"], WEATHER_MAX_AGE_S)
        if pulse is None:
            return "no fresh telemetry"
        return "; ".join(check_payload_preconditions(self.store, m["spec"], telemetry=pulse))

    @staticmethod
    def is_directive_ready(directive: dict[str, Any], telemetry: dict[str, Any] | None) -> tuple[bool, str]:
        min_tick = int(directive.get("min_tick") or 0)
        req_weather = str(directive.get("require_weather") or "").strip()
        req_asm = str(directive.get("require_assembly_id") or "").strip()
        req_tier = str(directive.get("require_link_tier") or "").strip()

        if not min_tick and not req_weather and not req_asm and not req_tier:
            return True, "unconditional"

        if telemetry is None:
            return False, "awaiting_first_telemetry_pulse"

        current_tick = int(telemetry.get("tick") or 0)
        if min_tick and current_tick < min_tick:
            return False, f"awaiting_tick_{min_tick}_current_{current_tick}"

        if req_weather:
            # "clear[,caution][;max_shear_ms=30][;max_lightning=0.15]" (thresholds optional, #47)
            head, *limits = req_weather.split(";")
            allowed = {w.strip().lower() for w in head.split(",") if w.strip()}
            wx = telemetry.get("home_weather") or {}
            clearance = str(wx.get("clearance") or "").lower()
            if allowed and clearance not in allowed:
                return False, f"weather_hold_{clearance or 'unknown'}"
            for lim in limits:
                key, _, val = lim.partition("=")
                field = {"max_shear_ms": "wind_shear_ms", "max_lightning": "lightning_risk"}.get(key.strip())
                if field is None:
                    return False, f"weather_hold_unknown_limit_{key.strip()}"
                got = wx.get(field)
                if got is None or float(got) >= float(val):
                    return False, f"weather_hold_{field}_{got}_limit_{val.strip()}"

        if req_tier and not req_asm:
            return False, "missing_required_assembly"
        if req_asm:
            allowed_tiers = {t.strip().lower() for t in req_tier.split(",") if t.strip()}
            assemblies = telemetry.get("assemblies") or []
            matched = next((a for a in assemblies if a.get("assembly_id") == req_asm), None)
            if not matched:
                return False, f"assembly_not_in_telemetry_{req_asm}"
            link_tier = str(matched.get("link_tier") or "").lower()
            if req_tier and link_tier not in allowed_tiers:
                return False, f"awaiting_link_tier_{req_tier}_current_{link_tier}"

        return True, "conditions_met"

    async def step_once(self) -> int:
        if self.writer and not self.writer.valid():
            return 0
        self.runtime.iterations += 1
        try:
            self.missions.step_all()  # verified packets -> enqueue the next directive
        except Exception as exc:
            self.runtime.last_error = f"missions: {exc}"
            log_event("control_loop", "mission_engine_error", level="error", error=str(exc))
        pending = self.store.list_directives(status="PENDING", limit=50)
        if not pending:
            self.runtime.held_batches_last_tick = 0
            return 0

        telem_entry = self.store.get_cache("latest_telemetry")
        telemetry = telem_entry["data"] if telem_entry else None

        dispatched = 0
        held = 0

        for directive in pending:
            idem_key = str(directive["idempotency_key"])
            if directive["mission_id"].startswith("swarm-") and not self.swarm_live:
                held += 1
                continue
            if str(directive.get("require_weather") or "").strip():
                # Weather must come from a pulse received in the last WEATHER_MAX_AGE_S with the stream
                # still advancing; a stale cache (ingestor down) must never certify "clear".
                pulse = fresh_pulse(self.store, self.store.get_cursor()["stream_epoch"], WEATHER_MAX_AGE_S)
                if pulse is None:
                    held += 1
                    continue
                ready, reason = self.is_directive_ready(directive, pulse)
            else:
                ready, reason = self.is_directive_ready(directive, telemetry)
            if not ready:
                held += 1
                continue
            hold = self.mission_dispatch_hold(directive)
            if hold:
                held += 1
                log_event("control_loop", "mission_precondition_hold", mission_id=directive.get("mission_id"), reason=hold)
                continue

            try:
                if self.writer and not self.writer.valid():
                    break
                if self.writer and not directive["mission_id"].startswith("swarm-") and any(
                    a.get("kind")=="launch_transit" for a in directive["actions"]
                ):
                    ids = (directive["idempotency_key"], directive["mission_id"])
                    proofs = [(self.store.get_cache("manual_approval:"+i) or {}).get("data",{}) for i in ids]
                    if not any(proof.get("actor") and proof.get("epoch")==self.store.get_cursor()["stream_epoch"]
                               and any(step.get("actions")==directive["actions"] for step in proof["steps"]) for proof in proofs):
                        held += 1
                        continue
                if not allow_dispatch(self.store, directive):
                    held += 1
                    continue
                res = await self.gate.submit(
                    idempotency_key=idem_key,
                    actions=directive["actions"],
                )
                queued = int(res.get("queued") or 0)
                dedup = bool(res.get("deduplicated"))
                self.store.mark_directive_submitted(idem_key, queued=queued, deduplicated=dedup)
                dispatched += 1
                self.runtime.dispatched_batches += 1
                log_event(
                    "control_loop",
                    "directive_submitted",
                    idempotency_key=idem_key,
                    mission_id=directive.get("mission_id"),
                    step_name=directive.get("step_name"),
                    queued=queued,
                    deduplicated=dedup,
                    trigger=reason,
                )
            except SpaceRaceAPIError as exc:
                if 400 <= exc.status_code < 500 and exc.status_code != 429:
                    self.store.mark_directive_failed(idem_key, str(exc))
                    self.runtime.last_error = str(exc)
                    log_event(
                        "control_loop",
                        "directive_rejected_4xx",
                        level="error",
                        idempotency_key=idem_key,
                        status_code=exc.status_code,
                        error=exc.message,
                    )
                else:
                    # Keep PENDING on 429/5xx so the next 1 s tick safely retries the same idempotency_key
                    self.runtime.last_error = str(exc)
                    log_event(
                        "control_loop",
                        "directive_transient_retry_next_tick",
                        level="warning",
                        idempotency_key=idem_key,
                        error=str(exc),
                    )
            except ValueError as exc:
                # Failed local preflight (bad key/batch): retrying can never succeed.
                self.store.mark_directive_failed(idem_key, str(exc))
                self.runtime.last_error = str(exc)
                log_event("control_loop", "directive_preflight_rejected", level="error", idempotency_key=idem_key, error=str(exc))
            except Exception as exc:
                self.runtime.last_error = str(exc)
                log_event(
                    "control_loop",
                    "directive_transport_retry_next_tick",
                    level="warning",
                    idempotency_key=idem_key,
                    error=str(exc),
                )

        self.runtime.held_batches_last_tick = held
        return dispatched

    async def run_forever(self, stop_event: asyncio.Event | None = None) -> None:
        if not self.settings.has_spacerace_credentials:
            self.runtime.active = False
            while stop_event is None or not stop_event.is_set():
                await asyncio.sleep(2.0)
            return

        self.runtime.active = True
        self.missions.resume()  # restart log: where each unfinished mission continues from
        while stop_event is None or not stop_event.is_set():
            try:
                await self.step_once()
            except asyncio.CancelledError:
                self.runtime.active = False
                raise
            except Exception as exc:
                self.runtime.last_error = str(exc)
                log_event("control_loop", "loop_error", level="error", error=str(exc))
            await asyncio.sleep(self.settings.control_tick_seconds)
