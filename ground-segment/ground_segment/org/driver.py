"""Launch driver: turns the org's approved payload-launch decision into real missions on the ground segment.

The org never talks to the game. It asks the ground segment (single writer, kill switch, payload review) to run
the team's own tested missions, in two stages:
  prep     buy propellant, refuel, upload and bind the vehicle survival program   (no launch)
  payload  build the insured power kit, bind ascent, launch, deploy, bind the payload program

A third stage comes first when the fleet is empty:
  vehicle  buy one Starter Lifter at the home pad (at most ORG_MAX_LAUNCHERS, counted when ordered, never on stale data)

Safety rules (all enforced here, in code):
  * Nothing is created unless the autonomy switch is ON, not halted, and autonomy.can_spend() says the cost
    keeps cash above the reserve and inside the autonomy budget.
  * A payload mission is created only after the ground segment's own preflight passes.
  * A launcher or fuel is bought only after a read-only preflight shows the ground segment accepts our payload template.
  * One org mission at a time. A create that fails ambiguously is never retried: autonomy halts for a person.
  * A mission that ends BLOCKED/FAILED halts autonomy.
  * Step approvals are given under a fixed, clearly labelled approver name and recorded by the ground segment's audit log.
"""

from __future__ import annotations

import time
from typing import Any

from ..log import log_event
from . import autonomy, execute, launch_ops
from .world import view

KEY = "org_launch_driver"
APPROVER = "org-ceo (autonomous, owner-authorized)"
DECISION_MAX_AGE_TICKS = 600
RETRY_SECONDS = 30
MAX_REFUSALS = 5
# Problems a preflight must report for a vehicle that does not exist yet. Anything else means the ground segment
# would not accept our payload mission (different template, paused writer, other work in flight).
EXPECTED_WITHOUT_VEHICLE = ("no ok receipt binding", "fuel outside the reviewed range", "Vehicle not healthy and idle at the home site")


class LaunchDriver:
    def __init__(self, org, kv, base_url: str, internal_key: str, write_key: str, http=None,
                 approver: str = APPROVER, clock=time.monotonic) -> None:
        self.org, self.kv = org, kv
        self.base_url, self.internal_key, self.write_key = base_url.rstrip("/"), internal_key, write_key
        self.http, self.approver, self.clock = http, approver, clock
        self._last_try = None

    # ------------------------------------------------------------ plumbing
    def configured(self) -> bool:
        return bool(self.base_url and self.internal_key and self.write_key)

    def state(self) -> dict[str, Any]:
        return ((self.kv.get_cache(KEY) or {}).get("data")) or {"status": "idle", "detail": "", "history": []}

    def _save(self, st: dict, **changes) -> dict:
        st.update(changes)
        st["history"] = (st.get("history") or [])[-15:]
        self.kv.set_cache(KEY, st)
        return st

    def _queue(self, decision_id: str | None, status: str, detail: str, tick: int) -> None:
        """Mirror the driver's state into the execution queue (one row per decision) so the portal shows it."""
        if not decision_id:
            return
        try:
            mode = "auto" if autonomy.state(self.kv).get("enabled") else "shadow"
            eid = execute.mission_id(decision_id)
            row = execute.get(self.org, eid)
            if not row or row["status"] != status or row["detail"] != str(detail)[:execute.MAX_DETAIL]:
                execute.record(self.org, eid, decision_id, mode, status, detail, None, tick)
        except Exception:  # noqa: BLE001 - the queue is a display; it must never stop the driver
            pass

    def _note(self, st: dict, tick: int, what: str) -> None:
        st.setdefault("history", []).append({"tick": tick, "what": what[:200]})
        log_event("org", "launch_driver", tick=tick, what=what[:200])

    async def _call(self, method: str, path: str, body: dict | None = None, approve: bool = False):
        headers = {"X-Internal-Key": self.internal_key}
        if approve:
            headers.update({"X-Swarm-Write-Key": self.write_key, "X-Approver": self.approver})
        url = self.base_url + path
        if self.http is not None:
            return await (self.http.post(url, json=body, headers=headers) if method == "POST" else self.http.get(url, headers=headers))
        import httpx

        async with httpx.AsyncClient(timeout=20) as client:
            return await (client.post(url, json=body, headers=headers) if method == "POST" else client.get(url, headers=headers))

    @staticmethod
    def _detail(resp) -> str:
        try:
            body = resp.json()
            return str(body.get("detail") or body.get("problems") or body)[:300]
        except Exception:  # noqa: BLE001
            return str(getattr(resp, "text", ""))[:300]

    async def _template_accepted(self) -> tuple[bool, str]:
        """Before spending on a launcher or fuel: would the ground segment accept the payload mission we send later?
        A read-only preflight for a placeholder vehicle; only the problems a missing vehicle must cause are tolerated."""
        try:
            resp = await self._call("POST", "/missions/preflight", {"mission_id": "org-template-probe", "spec": launch_ops.probe_spec()})
        except Exception as exc:  # noqa: BLE001 - no answer means no spending
            return False, f"preflight unreachable ({type(exc).__name__})"
        if resp.status_code != 200:
            return False, f"preflight returned {resp.status_code}"
        try:
            problems = [str(p) for p in (resp.json().get("problems") or [])]
        except Exception:  # noqa: BLE001
            return False, "preflight answer unreadable"
        other = [p for p in problems if not any(e in p for e in EXPECTED_WITHOUT_VEHICLE)]
        return (not other), "; ".join(other)[:200]

    def _decision(self, tick: int) -> dict | None:
        for d in self.org.decisions(limit=100):
            if d["kind"] == "launch_payload" and d["status"] in ("approved", "approved_override") \
                    and tick - int(d.get("tick") or 0) <= DECISION_MAX_AGE_TICKS:
                return d
        return None

    # ------------------------------------------------------------ one step per org cycle
    async def step(self, facts: dict) -> dict:
        tick = int(facts.get("tick") or 0)
        st = self.state()
        if not self.configured():
            return self._save(st, status="blocked", detail="ground segment connection not configured")
        if st.get("mission_id") and st.get("status") in ("sent", "running"):
            return await self._follow(st, facts, tick)
        return await self._start(st, facts, tick)

    async def _follow(self, st: dict, facts: dict, tick: int) -> dict:
        try:
            resp = await self._call("GET", f"/missions/{st['mission_id']}")
        except Exception as exc:  # noqa: BLE001 - a failed read changes nothing
            return self._save(st, detail=f"could not read mission ({type(exc).__name__})")
        if resp.status_code != 200:
            return self._save(st, detail=f"mission read returned {resp.status_code}")
        m = resp.json().get("mission") or {}
        status, idx = str(m.get("status", "")).upper(), int(m.get("step_index") or 0)
        steps = (m.get("spec") or {}).get("steps") or []
        name = steps[idx]["name"] if idx < len(steps) else "done"
        if status == "DONE":
            self._note(st, tick, f"{st['stage']} mission {st['mission_id']} done")
            self._queue(st.get("decision_id"), "done", f"{st['stage']} mission {st['mission_id']} complete", tick)
            return self._save(st, status="done", detail=f"{st['stage']} complete", mission_id=None, approved=[])
        if status != "RUNNING":
            reason = f"mission {st['mission_id']} is {status or 'unknown'} at step {name}: {str(m.get('last_error') or '')[:120]}"
            autonomy.halt(self.kv, reason)
            self.org.raise_attention(f"launch_mission_blocked:{st['mission_id']}", "vp_launch", "high",
                                     "launch_mission_blocked", reason, tick)
            self._note(st, tick, reason)
            self._queue(st.get("decision_id"), "halted", reason, tick)
            return self._save(st, status="halted", detail=reason)
        st = self._save(st, status="running", detail=f"step {idx + 1}/{len(steps)}: {name} ({m.get('phase')})")
        self._queue(st.get("decision_id"), "running", f"{st['stage']} mission {st['mission_id']}: {st['detail']}", tick)
        step = steps[idx] if idx < len(steps) else {}
        mark = f"{idx}:{m.get('attempt', 0)}"
        if step.get("approval") and mark not in (st.get("approved") or []):
            ok, why = autonomy.can_spend(self.kv, 0.0, facts.get("cash"))
            if not ok:
                return self._save(st, detail=f"step {name} awaits approval; not approving: {why}")
            chain = "true" if name == "launch" else "false"
            try:
                r = await self._call("POST", f"/missions/{st['mission_id']}/steps/{idx}/approve?chain={chain}", approve=True)
            except Exception as exc:  # noqa: BLE001
                return self._save(st, detail=f"approve call failed ({type(exc).__name__}); will try again")
            if r.status_code == 200:
                self._note(st, tick, f"approved step {name} of {st['mission_id']}")
                return self._save(st, approved=(st.get("approved") or []) + [mark])
            return self._save(st, detail=f"approve {name} returned {r.status_code}: {self._detail(r)}")
        return st

    async def _start(self, st: dict, facts: dict, tick: int) -> dict:
        decision = self._decision(tick)
        if not decision:
            return self._save(st, status="idle", detail="no approved payload-launch decision")
        cash = facts.get("cash")
        bought = list(st.get("launchers") or [])
        plan = launch_ops.plan((view("vp_launch", facts).get("assemblies") or []), cash, launchers_bought=len(bought))
        if plan["ok"] and plan["stage"] == "vehicle" and not (facts.get("data") or {}).get("fresh"):
            plan = {**plan, "ok": False, "reason": "the stream is not fresh: a launcher is never bought on old data"}
        did = decision["decision_id"]
        if not plan["ok"]:
            self._queue(did, "waiting", f"approved, not ready to fly: {plan['reason']}", tick)
            return self._save(st, status="idle", detail=f"not ready: {plan['reason']}")
        want = f"{plan['stage']} on {plan['assembly_id'] or 'a new launcher'} (${plan['cost_usd']:,.0f})"
        from . import strategist

        dest = next((a.get("destination_node") for s_ in plan["spec"]["steps"] for a in s_.get("actions", []) if a.get("destination_node")),
                    "leo_equatorial")
        broken = strategist.violations(self.org, tick, "launch_payload", dest)
        if broken:
            self._queue(did, "blocked", f"company rule blocks {want}: {'; '.join(broken)[:200]}", tick)
            return self._save(st, status="blocked", detail=f"company rule blocks {want}: {'; '.join(broken)[:200]}")
        ok, why = autonomy.can_spend(self.kv, plan["cost_usd"], cash)
        if not ok:
            off = not autonomy.state(self.kv).get("enabled")
            self._queue(did, "shadowed" if off else "waiting",
                        f"would run {want} as mission {plan['mission_id']} ({len(plan['spec']['steps'])} steps); {why}", tick)
            return self._save(st, status="waiting", detail=f"would run {want}; {why}")
        now = self.clock()
        if self._last_try is not None and now - self._last_try < RETRY_SECONDS:
            return st
        self._last_try = now
        if plan["stage"] in ("vehicle", "prep"):   # never buy a launcher or fuel for a flight the ground segment would refuse
            ok, why = await self._template_accepted()
            if not ok:
                detail = f"not starting {want}: the ground segment would not accept the payload mission ({why})"
                self._queue(did, "waiting", detail, tick)
                return self._save(st, status="waiting", detail=detail)
        body = {"mission_id": plan["mission_id"], "spec": plan["spec"]}
        if plan["stage"] == "payload":
            try:
                pre = await self._call("POST", "/missions/preflight", body)
            except Exception as exc:  # noqa: BLE001
                return self._save(st, status="waiting", detail=f"preflight unreachable ({type(exc).__name__})")
            if pre.status_code != 200 or not pre.json().get("checks_passed"):
                return self._save(st, status="waiting", detail=f"preflight not passed for {want}: {self._detail(pre)}")
        try:
            resp = await self._call("POST", "/missions", body, approve=True)
        except Exception as exc:  # noqa: BLE001 - the request may or may not have landed: a person must look
            reason = f"create {plan['mission_id']} failed ambiguously ({type(exc).__name__})"
            autonomy.halt(self.kv, reason)
            self._note(st, tick, reason)
            return self._save(st, status="halted", detail=reason)
        if resp.status_code == 200:
            autonomy.record_spend(self.kv, plan["cost_usd"], f"{plan['stage']} mission {plan['mission_id']}")
            self._note(st, tick, f"created {plan['stage']} mission {plan['mission_id']} for decision {decision['decision_id']}")
            self._queue(did, "sent", f"created {want} as mission {plan['mission_id']}", tick)
            if plan["stage"] == "vehicle":   # counted when ordered, so a restart can never order a second one
                bought = bought + [plan["mission_id"]]
            return self._save(st, status="sent", detail=f"created {want}", mission_id=plan["mission_id"], stage=plan["stage"],
                              assembly_id=plan["assembly_id"], decision_id=decision["decision_id"], approved=[], refusals=0,
                              launchers=bought)
        refusals = int(st.get("refusals") or 0) + 1
        detail = f"ground segment refused {want}: {resp.status_code} {self._detail(resp)}"
        if refusals >= MAX_REFUSALS:
            autonomy.halt(self.kv, detail)
            return self._save(st, status="halted", detail=detail, refusals=refusals)
        return self._save(st, status="waiting", detail=detail, refusals=refusals)
