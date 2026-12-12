"""Architecture 2 specialists: deterministic proposal generators for the #6 orchestrator.

Event Router   -> orchestrator.signals() (crash / rfp / milestone / heartbeat)
Strategist     -> Claude chooser in orchestrator.py, bounded by the directive below
Specialists    -> this module. Each reads OUR ledger (never the match server) and emits
                  typed, bounded `Proposal`s. They never write. The orchestrator offers the
                  eligible ones to Claude, and the MissionEngine + gate are the only writer.

  MissionPlanner  fuel the starter (buy + refuel, one batch) and launch it to the best shell
  FlightEngineer  safety veto: after a failed flight it GROUNDS every launch proposal until
                  a human records a newer qualification (cache `flight_qualified`)
  Trader          repay venture-credit debt when cash is comfortably above the reserve
  FDIR            repair faulted or low-health idle assemblies

Directive (Strategist / human, cache key `swarm_directive`):
  {"enabled": ["mission_planner", ...], "reserve_usd": 500000, "risk_cap_usd": 400000}

Human-set facts the specialists trust (set by P3 after HITL, never by an agent):
  cache `flight_qualified` = {"assembly_id": ..., "program": "ascent_v1", "bound": true,
                              "set_at_seq": <last_seq when recorded>}
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from astrokit.azimuth import corridor_azimuth
from astrokit.economy import price_rfp_bid
from astrokit.kepler import kepler
from astrokit.lambert import sweep_tof

from .market import market_brief
from .missions import launch_step
from .orbit_mission import STARTER_CAPACITY_T, WEATHER_DAN, fuel_plan
from .orchestrator import FAILED, Proposal

ID_OK = re.compile(r"^[a-zA-Z0-9_-]{1,36}$")
SHELL_INC = {"leo_equatorial": 2.5, "leo_freeflyer": 28.5, "leo_return": 51.64}
SHELL_ALT_KM = {"leo_equatorial": 400.0, "leo_freeflyer": 560.0, "leo_return": 400.0}


def pid(*parts: str) -> str:
    raw = "-".join(parts)
    raw = re.sub(r"[^a-zA-Z0-9_-]", "_", raw)
    if ID_OK.match(raw):
        return raw
    return raw[:27] + "-" + hashlib.sha256(raw.encode()).hexdigest()[:8]


@dataclass
class World:
    """Read-only view built from the ledger for one decision cycle."""

    epoch: int
    tick: int
    cash: float
    debt: float
    weather: str
    assemblies: list[dict[str, Any]]
    last_seq: int
    rfps: dict = field(default_factory=dict)
    failed_flights: list[dict[str, Any]] = field(default_factory=list)
    directive: dict[str, Any] = field(default_factory=dict)
    qualified: dict[str, Any] | None = None


def world_from_store(store, epoch: int, pulse: dict[str, Any]) -> World:
    flights = store._fetchall(
        "SELECT seq, payload_json FROM stream_packets WHERE stream_epoch=? AND kind='flight_playback' ORDER BY seq",
        (epoch,),
    )
    failed = []
    for f in flights:
        d = json.loads(f["payload_json"])
        if str(d.get("outcome", "")).lower() in FAILED:
            failed.append(dict(d, seq=f["seq"]))
    return World(
        epoch=epoch,
        tick=int(pulse["tick"]),
        cash=float(pulse.get("cash", pulse.get("cash_usd", 0)) or 0),
        debt=float(pulse.get("credit_debt", 0) or 0),
        weather=(pulse.get("home_weather") or {}).get("clearance", ""),
        assemblies=list(pulse.get("assemblies") or []),
        last_seq=int(store.get_cursor().get("last_seq", 0)),
        failed_flights=failed,
        directive=((store.get_cache("swarm_directive") or {}).get("data") or {}),
        qualified=((store.get_cache("flight_qualified") or {}).get("data")),
    )


def _proposal(
    w: World, id_: str, step: dict[str, Any], cost: int, revenue: int = 0, ttl: int = 40
) -> Proposal:
    return Proposal.model_validate(
        {
            "id": id_,
            "trigger": "heartbeat",
            "epoch": w.epoch,
            "expires_tick": w.tick + ttl,
            "max_cost_usd": int(cost),
            "revenue_usd": int(revenue),
            "spec": {"steps": [step]},
        }
    )


class MissionPlanner:
    name = "mission_planner"

    def __init__(self, cfg: dict[str, Any]):
        self.site = cfg[
            "home_site"
        ]  # {"id", "lat_deg", "min_azimuth_deg", "max_azimuth_deg"}
        self.shell = cfg.get("target_shell", "leo_equatorial")
        self.fuel_cost = int(cfg.get("fuel_cost_usd", 160_000))
        self.buy, self.load = fuel_plan()

    def propose(self, w):
        out = []
        for a in w.assemblies:
            asm = a.get("assembly_id")
            if not asm or a.get("in_transit") or a.get("has_fault"):
                continue
            if a.get("node_id") != self.site["id"]:
                transfer = w.directive.get("transfer")
                if (
                    transfer
                    and transfer.get("assembly_id") == asm
                    and transfer.get("origin") == a.get("node_id")
                ):
                    plan = transfer_proposal(w, transfer)
                    if plan:
                        out.append(plan)
                continue
            if (
                asm != "asm_starter_lifter_1"
                and str(a.get("label", "")).split(" #")[0] != "Starter Lifter Mk-I"
            ):
                continue
            fuel = a.get("fuel_t")
            if fuel is None:
                continue
            steps = []
            if fuel == 0:
                for c, t in self.buy.items():
                    steps.append(
                        {
                            "name": "buy_" + c,
                            "actions": [
                                {
                                    "kind": "spot_trade",
                                    "node_id": "earth",
                                    "commodity": c,
                                    "delta_tonnes": t,
                                }
                            ],
                            "receipt": {"contains": [f"bought {t:.2f}t {c}"]},
                        }
                    )
                steps.append(
                    {
                        "name": "fuel",
                        "require_assembly_id": asm,
                        "actions": [
                            {
                                "kind": "refuel_assembly",
                                "assembly_id": asm,
                                **{k + "_tonnes": v for k, v in self.load.items()},
                            }
                        ],
                        "receipt": {"contains": ["refueled", asm]},
                    }
                )
            q = w.qualified or {}
            ready = (
                q.get("assembly_id") == asm
                and q.get("bound") is True
                and q.get("site_qualified") is True
                and q.get("site_bound") is True
                and q.get("epoch") == w.epoch
                and q.get("program")
                and (fuel == 0 or fuel >= 0.95 * STARTER_CAPACITY_T)
            )
            if ready:
                az = corridor_azimuth(
                    self.site["lat_deg"],
                    self.site["min_azimuth_deg"],
                    self.site["max_azimuth_deg"],
                    SHELL_INC[self.shell],
                    alt_km=SHELL_ALT_KM[self.shell],
                )
                action = {
                    "kind": "launch_transit",
                    "assembly_id": asm,
                    "destination_node": self.shell,
                    "launch_azimuth_deg": round(az["az_deg"], 2),
                    "weather_override": False,
                }
                kit = q.get("kit_id")
                if kit:
                    if q.get("payload_qualified") is not True:
                        continue
                    action["kits"] = [kit]
                steps.append(
                    dict(
                        launch_step([action], asm),
                        require_weather=WEATHER_DAN.directive(),
                        require_assembly_id=asm,
                        receipt={"contains": ["ORBIT ACHIEVED (flt-"]},
                    )
                )
                if kit:
                    steps.append(
                        {
                            "name": "deploy",
                            "actions": [{"kind": "deploy_kit", "kit_id": kit}],
                        }
                    )
            if steps:
                label = pid("launch", asm, q["program"]) if ready else pid("fuel", asm)
                proposal = _proposal(
                    w, label, steps[0], self.fuel_cost if fuel == 0 else 0, ttl=60
                )
                proposal.spec["steps"] = steps
                out.append(proposal)
        return out


def transfer_proposal(w, plan):
    """Simulated Earth-orbit transfers only. Inputs are simultaneous km and km/s states."""
    tick = plan.get("departure_tick")
    if (
        type(tick) is not int
        or tick != w.tick
        or plan.get("epoch") != w.epoch
        or plan.get("qualified") is not True
    ):
        return None
    times = plan.get("hours", [])
    if not times or len(times) > 64 or not all(1 <= t <= 200000 for t in times):
        return None
    best, _ = sweep_tof(
        plan["position"],
        plan["velocity"],
        lambda seconds: kepler(
            plan["target_position"], plan["target_velocity"], seconds
        ),
        times,
    )
    if not best or not best["dv_total"] <= plan["available_km_s"]:
        return None
    asm = plan["assembly_id"]
    step = {
        "name": "transfer",
        "min_tick": tick,
        "require_assembly_id": asm,
        "actions": [
            {
                "kind": "launch_transit",
                "assembly_id": asm,
                "destination_node": plan["destination"],
                "tof_hours": best["tof_hours"],
            }
        ],
    }
    return _proposal(
        w, pid("transfer", asm, str(tick)), step, plan["max_cost_usd"], ttl=0
    )


class FlightEngineer:
    """Veto only. A failed flight newer than the latest human qualification grounds launches."""

    name = "flight_engineer"

    def __init__(self, cfg: dict[str, Any]):
        pass

    def grounded(self, w: World) -> dict[str, Any] | None:
        if not w.failed_flights:
            return None
        last = w.failed_flights[-1]
        q = w.qualified or {}
        if q.get("set_at_seq", -1) > last["seq"]:
            return None
        return {
            "flight_id": last.get("id"),
            "outcome": last.get("outcome"),
            "seq": last["seq"],
            "diagnostic": str(last.get("diagnostic", ""))[:200],
        }

    def propose(self, w: World) -> list[Proposal]:
        return []


class Trader:
    name = "trader"

    def __init__(self, cfg: dict[str, Any]):
        self.min_repay = float(cfg.get("min_repay_usd", 50_000))

    def propose(self, w: World) -> list[Proposal]:
        reserve = float(w.directive.get("reserve_usd", 500_000))
        amount = int(min(w.debt, w.cash - reserve))
        if w.debt <= 0 or amount < self.min_repay:
            return []
        return [
            _proposal(
                w,
                pid("repay", str(amount // 10_000)),
                {
                    "name": "repay",
                    "actions": [{"kind": "repay_credit", "amount": float(amount)}],
                    # ASSUMED receipt wording (no id field to match); verify against the first real receipt.
                    "receipt": {"contains": ["credit"]},
                },
                amount,
            )
        ]


class FDIR:
    name = "fdir"

    def __init__(self, cfg: dict[str, Any]):
        self.repair_cost = int(cfg.get("repair_cost_usd", 25_000))
        self.min_health = float(cfg.get("min_health", 0.6))

    def propose(self, w: World) -> list[Proposal]:
        out = []
        for a in w.assemblies:
            asm = a.get("assembly_id")
            health = a.get("health")
            faulted = a.get("has_fault") or a.get("fault_flag")
            if (
                not asm
                or a.get("in_transit")
                or a.get("link_tier") == "occluded_blackout"
            ):
                continue
            if faulted or (health is not None and float(health) < self.min_health):
                out.append(
                    _proposal(
                        w,
                        pid("repair", asm),
                        {
                            "name": "repair",
                            "actions": [
                                {"kind": "repair_assembly", "assembly_id": asm}
                            ],
                        },
                        self.repair_cost,
                    )
                )
        return out


class RfpBidder:
    """Only reviewed delivery quotes can produce bids. A listing alone cannot."""

    name = "rfp_bidder"

    def __init__(self, cfg):
        self.floor = cfg.get("reserve_usd", 0)
        self.quotes = cfg.get("delivery_quotes", {})

    def propose(self, w):
        out = []
        for r in w.rfps.get("facts", []):
            rid = r["id"]
            q = self.quotes.get(rid, {})
            if not q or q.get("epoch") != w.epoch or q.get("qualified") is not True:
                continue
            cost = q.get("cost_usd")
            eta = q.get("completion_tick")
            if (
                type(cost) not in (int, float)
                or not math.isfinite(cost)
                or cost <= 0
                or type(eta) is not int
                or not w.tick < r["closes"] <= eta <= r.get("deliver_by", 0)
            ):
                continue
            bid = price_rfp_bid(rid, r["ceiling"], cost, bond_on="ceiling")
            reserve = math.ceil(cost + r["bond_reserve"])
            if (
                not bid.bid
                or reserve + self.floor > w.cash
                or bid.ask_payout <= reserve
            ):
                continue
            step = {
                "name": "bid",
                "actions": [bid.action()],
                "receipt": {"contains": ["bid", rid]},
            }
            proposal = _proposal(w, pid("bid", rid), step, reserve, int(bid.ask_payout))
            out.append(
                proposal.model_copy(
                    update={
                        "trigger": "rfp",
                        "snapshot_tick": w.rfps["tick"],
                        "expires_tick": r["closes"] - 1,
                    }
                )
            )
        return out


ALL = {c.name: c for c in (MissionPlanner, FlightEngineer, Trader, FDIR, RfpBidder)}


class SpecialistPool:
    """Callable proposal provider for Orchestrator: pool(store, epoch, pulse, events) -> proposals."""

    def __init__(self, cfg: dict[str, Any], world_fn: Callable = world_from_store):
        self.cfg, self.world_fn = cfg, world_fn
        names = cfg.get("enabled", list(ALL))
        self.specialists = [ALL[n](cfg) for n in names]
        self.last_report: dict[str, Any] = {}

    def __call__(
        self, store, epoch: int, pulse: dict[str, Any], events: dict[str, Any]
    ) -> list[Proposal]:
        w = self.world_fn(store, epoch, pulse)
        from .readiness import review

        self.review = review(store, w, self.cfg.get("flight_review"))
        if events.get("rfp"):
            w.rfps = market_brief(store, w.tick).get("rfps", {})
            if self.review:
                self.review["contracts"] = [
                    dict(
                        id=r["id"],
                        max_cost_after_bond_usd=r["ceiling"] - r["bond_reserve"],
                        reviewed_quote=self.cfg.get("delivery_quotes", {})
                        .get(r["id"], {})
                        .get("qualified")
                        is True,
                    )
                    for r in w.rfps.get("facts", [])
                ]
        enabled = set(w.directive.get("enabled", [s.name for s in self.specialists]))
        cap = float(w.directive.get("risk_cap_usd", float("inf")))
        by_name: dict[str, list[Proposal]] = {}
        grounded = None
        for s in self.specialists:
            if s.name not in enabled:
                continue
            by_name[s.name] = s.propose(w)
            if isinstance(s, FDIR) and events.get("fault"):
                by_name[s.name] = [
                    p.model_copy(
                        update={"trigger": "fault", "source_seq": events["fault"][-1]}
                    )
                    for p in by_name[s.name]
                ]
            if isinstance(s, FlightEngineer):
                grounded = s.grounded(w)
        props, vetoed = [], []
        for ps in by_name.values():
            for p in ps:
                acts = [a for st in p.spec["steps"] for a in st.get("actions", [])]
                if grounded and any(a.get("kind") == "launch_transit" for a in acts):
                    vetoed.append(
                        {"id": p.id, "by": "flight_engineer", "why": grounded}
                    )
                elif p.max_cost_usd > cap:
                    vetoed.append(
                        {
                            "id": p.id,
                            "by": "strategist",
                            "why": f"cost > risk_cap {cap}",
                        }
                    )
                else:
                    props.append(p)
        seen, unique = set(), []
        for p in props:
            if p.id not in seen and p.id != "WAIT":
                seen.add(p.id)
                unique.append(p)
        self.last_report = {
            "tick": w.tick,
            "grounded": grounded,
            "vetoed": vetoed,
            "generated": {k: [p.id for p in v] for k, v in by_name.items()},
        }
        return unique[:16]
