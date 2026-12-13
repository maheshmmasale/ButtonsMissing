"""CEO and VP behaviour for the org loop. Deterministic policies; SHADOW ONLY (nothing reaches the game).

Each cycle (driven by the 5 s pulse):
  1. CEO review (every CEO_REVIEW_S): sets company and org goals with deadlines and budgets (goal messages, down).
  2. Each VP handles the NEW attention items of its own org: opens tasks, asks other orgs through service
     interfaces, and drafts proposals. Every proposal is scored by the CFO (ΔNEV) and decided by its approvers.
  3. VP review (every VP_REVIEW_S): each VP sends a fixed-size report up to the CEO.

Agents only see their need-to-know view (world.view) and only talk through messages.send / request_service.
Numbers in proposals carry a `sources` entry each; a proposal with unsourced numbers is not approvable.
"""

from __future__ import annotations

import time
from typing import Any

from . import capabilities, charters, messages, scoring
from . import constants as k
from .world import view

CEO_REVIEW_S = 300
VP_REVIEW_S = 120
STANDING_TICKS = 48        # every VP re-scores its open opportunities on fresh numbers this often (about 2 minutes)
PROPOSING = ("vehicle_idle_on_pad", "vehicle_needs_fuel", "no_launch_vehicle", "no_revenue_asset", "rfp_open", "no_revenue_line")
STALE_TASK_TICKS = 300     # reminder tasks this far past due are expired so they stop counting as workload
STALE_TASK_PREFIXES = ("att:", "gonogo:", "err:", "fdir:")
VPS = ["vp_launch", "vp_orbital", "vp_markets", "cfo", "vp_infra", "vp_ventures"]
LEO_NODES = {"leo_equatorial", "leo_freeflyer", "leo_return"}
POWER_KIT = {"cost_usd": k.POWER_KIT_COST_USD, "mass_t": k.POWER_KIT_MASS_T, "mwh_per_tick": k.POWER_KIT_MWH_PER_TICK,
             "source": "catalog import costs 179k x 1.25 site multiplier (org/constants.py)"}
APPRAISAL = k.APPRAISAL       # assumed 0.8 salvage x 1.10 active; verify on the first asset (#97)
FUEL_LOAD_USD = k.FUEL_LOAD_USD


def _n(x, default=0.0) -> float:
    try:
        return float(x) if x is not None else default
    except (TypeError, ValueError):
        return default


def _laplace(successes: int, total: int) -> float:
    return round((successes + 1) / (total + 2), 3)


class Company:
    """Holds the org store, the latest facts and per-run timers. One instance per process."""

    def __init__(self, org, clock=time.monotonic) -> None:
        self.org, self.clock = org, clock
        self.last_ceo = self.last_vp = self.last_standing = None
        self.facts: dict[str, Any] = {}
        self.stats = {"cycles": 0, "proposals": 0, "service_requests": 0}

    # ------------------------------------------------------------ service interfaces (answering side)
    def handlers(self) -> dict:
        f = self.facts

        def delivery_quote(args):
            v = view("vp_launch", f)
            asm = v.get("assemblies") or []
            ready = [a for a in asm if not a.get("off_earth") and not a.get("in_transit")]
            fuelled = [a for a in ready if _n(a.get("fuel_t")) >= 500]
            fl = v.get("flights") or {}
            total, failed = int(_n(fl.get("total"))), int(_n(fl.get("failed")))
            ok = bool(ready) and _n(args.get("payload_t")) <= 13.5 and args.get("node") in LEO_NODES
            tick = int(_n(f.get("tick")))
            return {"feasible": ok, "p_success": _laplace(total - failed, total),
                    "cost_usd": 0.0 if fuelled else FUEL_LOAD_USD, "earliest_tick": tick + (5 if fuelled else 20),
                    "internal_note": "not shared"}   # filtered out by the interface contract

        def score(args):
            return {}

        def asset_status(args):
            a = next((x for x in (view("vp_orbital", f).get("assemblies") or []) if x.get("assembly_id") == args.get("assembly_id")), None)
            h = _n(a.get("health"), 0) if a else 0
            return {"available": bool(a) and not a.get("in_transit"), "health_band": "ok" if h >= 0.8 else "degraded" if h >= 0.4 else "critical",
                    "revenue_per_tick": _n(f.get("revenue_per_tick"))}

        def price_quote(args):
            m = (view("vp_markets", f).get("market") or {}).get(args.get("item")) or {}
            sat = _n(m.get("saturation"))
            return {"unit_price": _n(m.get("price")), "depth": round(max(0.0, 1 - sat), 3),
                    "trend": "oversupplied" if sat > 1 else "open"}

        def data_status(args):
            d = view("vp_infra", f).get("data") or {}
            return {"fresh": bool(d.get("fresh")), "lag_ticks": int(_n(d.get("last_packet_age_s")) // 2.5), "dispatch_open": False}

        def build_request(args):
            cap, due = str(args.get("capability") or ""), int(_n(args.get("needed_by_tick")))
            tid = f"build:{capabilities.slug(cap)}"
            self.org.add_task("vp_infra", "platform_eng", f"Build: {cap}", self.tick, due_tick=due,
                              detail={"reason": str(args.get("reason") or "")}, task_id=tid)
            return {"accepted": True, "task_id": tid, "eta_tick": due}

        return {("vp_infra", "build_request"): build_request, ("vp_launch", "delivery_quote"): delivery_quote, ("cfo", "score"): score,
                ("vp_orbital", "asset_status"): asset_status, ("vp_markets", "price_quote"): price_quote,
                ("vp_infra", "data_status"): data_status}

    def ask(self, sender, provider, interface, args) -> dict:
        self.stats["service_requests"] += 1
        return messages.request_service(self.org, self.handlers(), sender, provider, interface, args, self.tick)

    # ------------------------------------------------------------ voting and deciding
    def vote(self, agent: str, proposal: dict, memo: dict) -> str:
        """Deterministic approver policy (CFO's vote is set by the memo inside scoring.decide)."""
        if memo.get("verdict") != "approve":
            return "no"
        if agent == "ceo":   # the CEO funds positive-ΔNEV bets inside the proposer's goal budget
            budgets = [_n(g.get("budget_usd")) for g in self.org.goals(proposal["proposer"])]
            room = (max(budgets) if budgets else 0.0) + _n(memo.get("incentive_usd"))   # an owner incentive widens the envelope
            return "yes" if not budgets or proposal["cost_usd"] <= room else "no"
        if agent != proposal["proposer"]:   # an affected VP agrees only if it has capacity (work not yet past due)
            live = [t for t in self.org.tasks(org=agent, status="open") if t.get("due_tick") is None or t["due_tick"] >= self.tick]
            return "yes" if len(live) < 6 else "no"
        return "yes"

    def propose(self, p: dict) -> dict:
        self.stats["proposals"] += 1
        from . import strategist

        dest = next((a.get("destination_node") for a in p.get("actions", []) if a.get("destination_node")), None)
        broken = strategist.violations(self.org, self.tick, p["kind"], dest)
        prior = next((d for d in self.org.decisions(limit=500) if d["decision_id"] == p["id"]), None)
        revision = int(_n(((prior or {}).get("memo") or {}).get("revision"))) + 1   # how many times this was re-scored
        if broken:   # company rules learned from past failures come before any scoring
            memo = {"verdict": "rule_violation", "rules": broken, "cost_usd": p["cost_usd"], "revision": revision}
            self.org.record_decision(p["proposer"], p["title"], p["kind"], p["cost_usd"], None, memo, ["strategist"],
                                     {"strategist": "no"}, "rejected", p.get("actions", []), self.tick, decision_id=p["id"])
            return {"decision_id": p["id"], "status": "rejected", "approvers": ["strategist"], "votes": {"strategist": "no"}, "memo": memo}
        cfo = view("cfo", self.facts)
        memo = {**scoring.score_proposal(p, cfo.get("cash"), int(_n(self.facts.get("ticks_left")))), "revision": revision}
        approvers = charters.approvers(p["proposer"], p["cost_usd"], p.get("new_business", False), tuple(p.get("affected", ())))
        votes = {a: self.vote(a, p, memo) for a in approvers if a != "cfo"}
        return scoring.decide(self.org, p, memo, votes, self.tick)

    # ------------------------------------------------------------ CEO
    def ceo_review(self) -> None:
        f, t = view("ceo", self.facts)["company"], self.tick
        nev, left = _n(f.get("nev")), int(_n(f.get("ticks_left")))
        reports = self.org.latest_reports()
        tight = reports.get("cfo", {}).get("status") == "red"   # reserve under pressure: halve discretionary budgets
        scale = 0.5 if tight else 1.0
        said = ((self.org.db.get_cache("org_ceo_directive") or {}).get("data")) or {}
        if not tight and said.get("budget_scale") in ("0.5", "1.0", "1.5") and 0 <= t - int(_n(said.get("tick"))) <= 600:
            scale = float(said["budget_scale"])   # the CEO's own review widens or narrows the envelopes, in fixed steps only
        self.org.set_goal("ceo", "ceo", "Maximize NEV at match end", "nev", round(nev + 250_000, 0), t, deadline_tick=t + min(1200, left))
        plan = [
            ("vp_launch", "Launch the ready vehicle and keep it alive in orbit", "vehicles_in_orbit", 1, 600, 400_000),
            ("vp_orbital", "Bring the first revenue asset online", "revenue_per_tick", 1000, 1500, 700_000),
            ("vp_markets", "Close the first paid contract", "contracts_completed", 1, 800, 50_000),
            ("cfo", "Hold the cash reserve; score every proposal", "cash", scoring.RESERVE_FLOOR_USD, left, 0),
            ("vp_infra", "Zero data gaps and zero paid-telemetry spend", "gaps", 0, left, 20_000),
            ("vp_ventures", "Bring one new revenue line to the Investment Committee", "ventures_proposed", 1, 900, 25_000),
        ]
        for owner, objective, kpi, target, horizon, budget in plan:
            deadline, budget = t + min(horizon, left), budget * scale
            self.org.set_goal(owner, "ceo", objective, kpi, target, t, deadline_tick=deadline, budget_usd=budget)
            messages.send(self.org, "goal", "ceo", owner, t,
                          {"objective": objective, "kpi": kpi, "target": target, "deadline_tick": deadline, "budget_usd": budget}, ttl_ticks=400)

    def request_builds(self) -> None:
        """Each VP asks the platform team to build its first two missing capabilities (idempotent by task id)."""
        t = self.tick
        for vp in VPS:
            for c in capabilities.missing(vp)[:2]:
                reason = f"blocks goal of {vp}" + (f" (issue #{c['issue']})" if c.get("issue") else "")
                if vp == "vp_infra":
                    self.org.add_task("vp_infra", "platform_eng", f"Build: {c['capability']}", t, due_tick=t + 600,
                                      detail={"reason": reason}, task_id=f"build:{capabilities.slug(c['capability'])}")
                else:
                    self.ask(vp, "vp_infra", "build_request", {"capability": c["capability"], "needed_by_tick": t + 600, "reason": reason})

    # ------------------------------------------------------------ VP reactions to attention items
    def handle(self, item: dict) -> None:
        owner, kind, key, t = item["org"], item["kind"], item["key"], self.tick
        if kind.startswith(("task_overdue", "goal_overdue")):   # a notice about an earlier notice needs no new task
            return
        fn = getattr(self, f"_{owner}_{kind.split(':')[0]}", None)
        if fn:
            fn(item)
        elif item["severity"] == "high" and owner != "ceo":   # anything unhandled and serious goes up as an alert
            messages.send(self.org, "alert", owner, "ceo", t, {"severity": "high", "summary": item["summary"][:200]})
        self.org.add_task(owner, "ic", f"Follow up: {item['summary'][:120]}", t, due_tick=t + 120, task_id=f"att:{key}")

    def launch_incentive(self) -> float:
        """Owner-set value of one launch (portal, board key). 0 unless the owner raised it."""
        try:
            from . import autonomy
            return max(0.0, float(autonomy.state(self.org.db).get("launch_incentive_usd") or 0.0))
        except Exception:  # noqa: BLE001 - no incentive is the safe reading
            return 0.0

    def _launch_odds(self) -> dict:
        """P(a launched asset is still alive at match end) from our own record: reached orbit x survived in orbit."""
        fl = view("vp_launch", self.facts).get("flights") or {}
        total, failed = int(_n(fl.get("total"))), int(_n(fl.get("failed")))
        reached = max(0, total - failed)
        alive = min(reached, len([a for a in self.facts.get("assemblies") or [] if a.get("off_earth")]))
        p_orbit, p_survive = _laplace(reached, total), _laplace(alive, reached)
        return {"p": round(p_orbit * p_survive, 3),
                "source": f"reached orbit {reached}/{total} x still alive in orbit {alive}/{reached}, each with Laplace smoothing"}

    def _vp_launch_no_launch_vehicle(self, item):
        """Empty fleet: propose the whole campaign (buy a launcher, fuel it, fly the power kit). Scored on our own record."""
        t, odds = self.tick, self._launch_odds()
        lifter, kit = k.LAUNCHER_COST_USD, k.POWER_KIT2_COST_USD
        price = self.ask("vp_launch", "vp_markets", "price_quote", {"item": "beamed_energy", "node": "leo_equatorial"})
        unit = _n(price.get("unit_price"))
        self.propose({
            "id": "launch:campaign", "proposer": "vp_launch", "kind": "launch_payload", "new_business": False, "affected": ["vp_orbital"],
            "title": "Launch campaign: buy a launcher, fuel it and fly the power kit to leo_equatorial",
            "cost_usd": round(lifter + k.FUEL_LOAD_USD + kit * (1 + k.INSURANCE_PREMIUM), 2),
            "p_success": odds["p"],
            "value_success": round(k.SALVAGE_FACTOR * lifter + k.APPRAISAL * kit, 2), "value_loss": 0.0,
            "earnings_per_tick": round(k.POWER_KIT2_MWH_PER_TICK * unit, 2), "ticks_to_revenue": 60,
            "incentive_usd": self.launch_incentive(),
            "actions": [{"kind": "launch_transit", "assembly_id": "new-launcher", "destination_node": "leo_equatorial", "launch_azimuth_deg": 87.5}],
            "sources": {"p_success": odds["source"],
                        "value_success": f"launcher at {k.SALVAGE_FACTOR} x cost (fleet value) + kit at {k.APPRAISAL} x cost (appraisal assumption, #97)",
                        "value_loss": "everything at risk is already in cost; the 45% insurance pays only on a launch failure and is not counted",
                        "cost_usd": "launcher receipt seq 5091 + fuel receipts + kit receipt seq 5111 with the 8% premium (org/constants.py)",
                        "earnings_per_tick": f"vp_markets price_quote {unit} ({price.get('trend')}) x {k.POWER_KIT2_MWH_PER_TICK} MWh/tick (unverified output)"}})
        self.org.add_task("vp_launch", "launch_director", "Run the launch campaign when it is approved: launcher, fuel, power kit", t,
                          due_tick=t + 300, task_id="campaign:launcher")

    def _vp_launch_vehicle_idle_on_pad(self, item):
        v, t = view("vp_launch", self.facts), self.tick
        cands = [a for a in v.get("assemblies") or [] if not a.get("off_earth") and not a.get("in_transit")
                 and a.get("health") is not None and _n(a.get("health")) == 1 and not a.get("has_fault")]
        asm = next((a for a in cands if _n(a.get("fuel_t")) >= 519), None) or (cands[0] if cands else None)
        if not asm:
            return
        aid = asm["assembly_id"]
        prior = next((d for d in self.org.decisions(limit=500) if d["decision_id"] == f"launch:{aid}"), None)
        if prior:
            age = t - int(_n(prior.get("tick")))
            if prior["status"] == "approved" and age < 400:   # an approved launch stays put while the driver works on it
                return
        odds = self._launch_odds()
        price = self.ask("vp_launch", "vp_markets", "price_quote", {"item": "beamed_energy", "node": "leo_equatorial"})
        unit = _n(price.get("unit_price"))
        hull = _n(self.facts.get("fleet_value"), 200_000.0)
        fuelled = asm.get("fuel_t") is not None and _n(asm.get("fuel_t")) >= 1
        kit = k.POWER_KIT2_COST_USD
        self.propose({
            "id": f"launch:{aid}", "proposer": "vp_launch", "kind": "launch_payload", "new_business": False, "affected": ["vp_orbital"],
            "title": f"Fly the power-beaming kit on {aid} to leo_equatorial",
            "cost_usd": round(kit * (1 + k.INSURANCE_PREMIUM) + (0.0 if fuelled else k.FUEL_LOAD_USD), 2),
            "p_success": odds["p"],
            "incentive_usd": self.launch_incentive(),
            "value_success": round(k.APPRAISAL * kit, 2),
            "value_loss": max(0.0, round(hull - k.INSURANCE_PAYOUT * kit, 2)),
            "earnings_per_tick": round(k.POWER_KIT2_MWH_PER_TICK * unit, 2), "ticks_to_revenue": 40,
            "actions": [{"kind": "launch_transit", "assembly_id": aid, "destination_node": "leo_equatorial", "launch_azimuth_deg": 87.5}],
            "sources": {"p_success": odds["source"],
                        "value_success": f"{k.APPRAISAL} x kit cost (appraisal assumption, #97)",
                        "value_loss": "leaderboard fleet_value less insured part of the kit (45% payout)",
                        "cost_usd": "kit cost + 8% insurance premium (org/constants.py)" + ("" if fuelled else " + fuel load receipts"),
                        "earnings_per_tick": f"vp_markets price_quote {unit} ({price.get('trend')}) x {k.POWER_KIT2_MWH_PER_TICK} MWh/tick (unverified output)"}})
        self.org.add_task("vp_launch", "human:launch_director", "Watch the autonomous payload launch (go/no-go is automatic when autonomy is on)", t,
                          due_tick=t + 200, task_id=f"gonogo:{aid}")

    _vp_launch_vehicle_needs_fuel = _vp_launch_vehicle_idle_on_pad

    def _vp_launch_flight_failed(self, item):
        t = self.tick
        self.org.add_task("vp_launch", "flight_engineer", "Root-cause the failed flight and requalify (sweep + stand)", t,
                          due_tick=t + 300, task_id=f"rca:{self.facts.get('flights', {}).get('last_tick')}")
        messages.send(self.org, "alert", "vp_launch", "ceo", t, {"severity": "high", "summary": "Flight failed; launches grounded until requalified"})

    def _vp_orbital_no_revenue_asset(self, item):
        t = self.tick
        quote = self.ask("vp_orbital", "vp_markets", "price_quote", {"item": "beamed_energy", "node": "leo_equatorial"})
        lift = self.ask("vp_orbital", "vp_launch", "delivery_quote", {"payload_t": POWER_KIT["mass_t"], "node": "leo_equatorial", "by_tick": t + 600})
        cost = POWER_KIT["cost_usd"] + _n(lift.get("cost_usd"))
        self.propose({
            "id": "asset:power_kit_leo", "proposer": "vp_orbital", "kind": "revenue_asset", "new_business": False, "affected": ["vp_launch"],
            "title": "Build and fly a 2x power-beaming kit to leo_equatorial", "cost_usd": cost,
            "p_success": _n(lift.get("p_success"), 0.5) if lift.get("feasible") else 0.0,
            "value_success": round(APPRAISAL * POWER_KIT["cost_usd"], 2), "value_loss": _n(self.facts.get("fleet_value"), 200_000.0),
            "earnings_per_tick": round(POWER_KIT["mwh_per_tick"] * _n(quote.get("unit_price")), 2),
            "ticks_to_revenue": max(0, int(_n(lift.get("earliest_tick"), t)) - t + 20),
            "actions": [{"kind": "register_blueprint", "name": "bm-power-kit", "frame": "frame_orbital",
                         "modules": ["solar_power_transmitter", "solar_power_transmitter", "radiator"]}],
            "sources": {"p_success": "vp_launch delivery_quote", "value_success": f"{APPRAISAL} x build cost (appraisal assumption, #97)",
                        "value_loss": "lifter hull lost with a failed launch (leaderboard fleet_value); build cost is already in cost", "cost_usd": POWER_KIT["source"] + " + launch quote",
                        "earnings_per_tick": "vp_markets price_quote x 2.97 MWh/tick"}})

    def _vp_orbital_asset_unhealthy(self, item):
        t = self.tick
        self.org.add_task("vp_orbital", "fdir", f"Stabilise asset: {item['summary'][:100]}", t, due_tick=t + 40, task_id=f"fdir:{item['key']}")
        messages.send(self.org, "alert", "vp_orbital", "ceo", t, {"severity": "high", "summary": item["summary"][:200]})

    def _vp_markets_rfp_open(self, item):
        t, rfp_id = self.tick, item["kind"].split(":", 1)[-1]
        rfp = next((r for r in (view("vp_markets", self.facts).get("rfps") or {}).get("open", []) if r.get("id") == rfp_id), None)
        if not rfp:
            return
        lift = self.ask("vp_markets", "vp_launch", "delivery_quote", {"payload_t": 10.0, "node": "leo_equatorial", "by_tick": int(_n(rfp.get("bid_deadline_tick")))})
        deliverable = bool(lift.get("feasible")) and str(rfp.get("kind")) in ("comms_coverage", "sustained_power")
        payout, cost = _n(rfp.get("payout")), _n(lift.get("cost_usd")) + POWER_KIT["cost_usd"]
        self.propose({
            "id": f"rfp:{rfp_id}", "proposer": "vp_markets", "kind": "rfp_bid", "new_business": False, "affected": ["vp_launch", "vp_orbital"],
            "title": f"Bid on RFP {rfp_id} (ceiling ${payout:,.0f})", "cost_usd": cost + 0.10 * payout,
            "p_success": round(_n(lift.get("p_success")) * 0.6, 3) if deliverable else 0.0,
            "value_success": round(0.9 * payout, 2), "value_loss": round(0.10 * payout, 2), "earnings_per_tick": 0.0, "ticks_to_revenue": 0,
            "actions": [{"kind": "submit_rfp_bid", "rfp_id": rfp_id, "ask_payout": round(0.9 * payout, 2)}],
            "sources": {"p_success": "vp_launch delivery_quote x 0.6 service-delivery prior" if deliverable else "not deliverable with current capability",
                        "value_success": "bid at 90% of ceiling", "value_loss": "10% performance bond", "cost_usd": "bond + kit + launch quote"}})

    def _vp_markets_no_listings(self, item):
        self.org.add_task("vp_markets", "sales", "Publish house listings (survival autopilot, ascent licence)", self.tick,
                          due_tick=self.tick + 100, task_id="sales:list-house")

    def _cfo_reserve_breach(self, item):
        messages.send(self.org, "alert", "cfo", "ceo", self.tick, {"severity": "high", "summary": "Cash below the $1.0M reserve floor: freeze discretionary spend"})

    def _vp_infra_stream_stale(self, item):
        messages.send(self.org, "alert", "vp_infra", "ceo", self.tick, {"severity": "high", "summary": "Stream stale: decisions are running on old data"})
        self.org.add_task("vp_infra", "uptime", "Restore the stream; pause dispatch until fresh", self.tick, due_tick=self.tick + 20, task_id="infra:stream")

    def _vp_infra_dsn_spend(self, item):
        messages.send(self.org, "alert", "vp_infra", "cfo", self.tick, {"severity": "high", "summary": item["summary"][:200]})
        self.org.add_task("vp_infra", "cost_watch", "Find the client pulling paid telemetry", self.tick, due_tick=self.tick + 40, task_id="infra:dsn")

    def _vp_ventures_no_revenue_line(self, item):
        t, v = self.tick, view("vp_ventures", self.facts)
        listings = v.get("listings") or {}
        median = _n(listings.get("software_median"), 9000.0)
        ours = len(listings.get("ours") or [])
        self.propose({
            "id": "venture:transfer_planning", "proposer": "vp_ventures", "kind": "new_business", "new_business": True, "affected": ["vp_launch", "vp_markets"],
            "title": "New line: transfer-window planning as a paid service", "cost_usd": 0.0,
            "p_success": 0.2, "value_success": round(2 * median, 2), "value_loss": 0.0, "earnings_per_tick": 0.0, "ticks_to_revenue": 0,
            "actions": [{"kind": "publish_service_listing", "service_kind": "survey_intel", "node_id": "earth", "unit_price": median, "capacity": 20.0,
                         "description": "Integer-tick transfer plans (departure tick, tof_hours, dv) for GEO, Gateway, SEL1."}],
            "sources": {"p_success": f"prior: no sale yet across our {ours} listings", "value_success": "2 sales at the market median software price",
                        "value_loss": "no capital at risk", "cost_usd": "reuses the existing planner"}})
        self.org.set_goal("vp_ventures", "vp_ventures", "Pilot the transfer-planning service", "ventures_proposed", 1, t, deadline_tick=t + 600, budget_usd=0)

    # ------------------------------------------------------------ standing review
    def standing_review(self, skip=()) -> list[str]:
        """Re-score every open opportunity on current numbers (prices, cash, rules and ticks left all move)."""
        t, done, seen = self.tick, [], set()
        for task in self.org.tasks(status="open", limit=500):   # expire stale reminders first: they are not real workload
            due = task.get("due_tick")
            if due is not None and t - due > STALE_TASK_TICKS and str(task["task_id"]).startswith(STALE_TASK_PREFIXES):
                self.org.update_task(task["task_id"], "expired")
        for item in self.org.attention():
            kind = str(item["kind"])
            base = kind.split(":")[0]
            fn = getattr(self, f"_{item['org']}_{base}", None) if base in PROPOSING else None
            mark = (getattr(fn, "__name__", ""), kind if ":" in kind else "")
            if fn is None or mark in seen or item["item_id"] in skip:
                continue
            seen.add(mark)
            try:
                fn({"org": item["org"], "kind": kind, "key": item["item_id"], "severity": item["severity"], "summary": item["summary"]})
                done.append(kind)
            except (messages.MessageError, ValueError, KeyError, TypeError):   # one bad proposal must not stop the others
                done.append(f"error:{kind}")
        return done

    # ------------------------------------------------------------ reports up
    def vp_reports(self) -> None:
        latest = self.org.latest_reports()
        for vp in VPS:
            r = latest.get(vp)
            if r:
                kp = {k: v for k, v in list((r.get("kpis") or {}).items())[:6]}
                messages.send(self.org, "report", vp, "ceo", self.tick,
                              {"status": r["status"], "kpis": kp, "top_risk": r.get("top_risk", "")[:160], "ask": r.get("ask", "")[:160]})

    # ------------------------------------------------------------ one cycle
    @property
    def tick(self) -> int:
        return int(_n(self.facts.get("tick")))

    def cycle(self, facts: dict, new_items: list[dict]) -> dict:
        self.facts = facts
        self.stats["cycles"] += 1
        now, did = self.clock(), []
        if self.last_ceo is None or now - self.last_ceo >= CEO_REVIEW_S:
            self.ceo_review()
            self.request_builds()
            self.last_ceo = now
            did.append("ceo_review")
        for item in new_items:
            try:
                self.handle(item)
                did.append(f"handled:{item['key']}")
            except (messages.MessageError, ValueError, KeyError, TypeError) as exc:   # one bad item must not stop the org
                self.org.add_task(item.get("org", "ceo"), "ic", f"Handler error {type(exc).__name__}: {str(exc)[:120]}", self.tick,
                                  task_id=f"err:{item.get('key')}")
                did.append(f"error:{item.get('key')}")
        fresh = {i["key"] for i in new_items}
        if self.tick and (self.last_standing is None or not 0 <= self.tick - self.last_standing < STANDING_TICKS):
            self.last_standing = self.tick
            did += [f"rescored:{k}" for k in self.standing_review(skip=fresh)]
        if self.last_vp is None or now - self.last_vp >= VP_REVIEW_S:
            self.vp_reports()
            self.last_vp = now
            did.append("vp_reports")
        return {"did": did, **self.stats}
