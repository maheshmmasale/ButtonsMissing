"""HTTP /status endpoint for floor judging and $0-DSN team query + directive API."""

from __future__ import annotations

import os
import time
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field

from .config import Settings
from .control_loop import ControlLoopRuntimeState
from .db import GroundStore
from .ingestor import IngestorRuntimeState
from .market_trend import compute_macro_trend
from .missions import MissionEngine
from .ranks import Leaderboard, board_json, build_ranks, default_ranks_db, render_ranks_html
from .events import ALL_KINDS, query_events, render_events_html, to_csv
from .ingestor import IngestorRuntimeState
from .launches import DEFAULT_RESULTS_DIR, LaunchLog, default_launches_db
from .log import log_event
from .missions import MissionEngine
from .ranks import (
    Leaderboard,
    board_json,
    build_ranks,
    default_ranks_db,
    render_ranks_html,
)
from .status import StatusTracker, build_snapshot, render_html


class MissionCreateRequest(BaseModel):
    mission_id: str = Field(..., min_length=1)
    spec: dict[str, Any] = Field(..., description="{'steps': [{name, actions?, evidence?, ...}]}; see missions.py")


class DirectiveCreateRequest(BaseModel):
    idempotency_key: str = Field(..., min_length=1, description="Deterministic key e.g. mission01-fuel-t0")
    actions: list[dict[str, Any]] = Field(..., min_length=1)
    mission_id: str = ""
    step_name: str = ""
    min_tick: int = 0
    require_weather: str = Field(default="", description="e.g. 'clear' or 'clear,caution'")
    require_assembly_id: str = ""
    require_link_tier: str = Field(default="", description="e.g. 'high_gain_pass'")


def create_app(
    settings: Settings,
    store: GroundStore,
    ingestor_state: IngestorRuntimeState,
    control_state: ControlLoopRuntimeState,
    leaderboard: Leaderboard | None = None,
    launch_log: LaunchLog | None = None,
) -> FastAPI:
    app = FastAPI(
        title="Space Race Ground Segment",
        version="1.0.0",
        description="16-tick WebSocket ingestor, SQLite WAL / PostgreSQL store, and 1 s deterministic control plane.",
    )

    def verify_internal_key(x_internal_key: str | None = Header(default=None)) -> None:
        if settings.internal_api_key and x_internal_key != settings.internal_api_key:
            raise HTTPException(status_code=401, detail="Missing or invalid X-Internal-Key header")

    @app.get("/", response_class=HTMLResponse)
    def dashboard() -> str:
        return DASHBOARD_HTML

    @app.get("/public/feed")
    def public_feed() -> dict[str, Any]:
        return {
            "macro_trend": compute_macro_trend(store.market_history("macro", 0, 20)),
            "recent_flights": store.query_flights(limit=10),
            "recent_receipts": [
                {
                    "tick": r["tick"],
                    "ok": bool(r["ok"]),
                    "summary": r["summary"],
                    "created_id": r["created_id"],
                }
                for r in store.query_receipts(limit=12)
            ],
        }

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True, "storage_backend": store.backend_name}

    from .swarm_status import history_route
    from .swarm_status import snapshot as swarm_snapshot
    history_route(app,store,settings.internal_api_key)
    def writer_status():
        writer = getattr(app.state,"writer",None)
        return writer.status() if writer else {"holder":False,"writer_id":None}

    tracker = StatusTracker()
    if launch_log is None:
        launch_log = LaunchLog(
            os.environ.get("HITL_RESULTS_DIR", DEFAULT_RESULTS_DIR),
            default_launches_db(settings.db_path) if settings.db_path else "",
        )

    def snapshot_fn() -> dict[str, Any]:
        snap = build_snapshot(store, tracker, ingestor_state, control_state)
        snap["strategy"] = swarm_snapshot(store,1)
        snap["launches"] = launch_log.summary(store)
        snap["recent_events"] = query_events(store, launch_log.hitl_entries(), limit=8)["events"]
        return snap

    def _events(kind: str, category: str, milestones: str, before_tick: int | None, limit: int) -> dict[str, Any]:
        kinds = tuple(k for k in kind.split(",") if k in ALL_KINDS) or ALL_KINDS
        return query_events(store, launch_log.hitl_entries(), kinds=kinds, category=category,
                            milestones_only=milestones not in ("", "0", "false"), before_tick=before_tick, limit=limit)

    @app.get("/events", response_model=None)
    def events_page(kind: str = "", category: str = "", milestones: str = "", before_tick: int | None = None,
                    limit: int = Query(default=200, ge=1, le=500), format: str = "") -> Any:
        """Read-only event record from the ledger (+ HITL runs). ?format=json for machines."""
        result = _events(kind, category, milestones, before_tick, limit)
        if format == "json":
            return result
        params = {"kind": kind, "category": category, "milestones": milestones, "before_tick": before_tick,
                  "limit": limit if limit != 200 else None}
        return HTMLResponse(render_events_html(result, params), headers={"Cache-Control": "no-store"})

    @app.get("/events.csv", response_model=None)
    def events_csv(kind: str = "", category: str = "", milestones: str = "", before_tick: int | None = None,
                   limit: int = Query(default=500, ge=1, le=500)) -> Any:
        return Response(to_csv(_events(kind, category, milestones, before_tick, limit)), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="buttonsmissing-events.csv"'})
    if leaderboard is None:
        leaderboard = Leaderboard(settings.spacerace_api_url, default_ranks_db(settings.db_path) if settings.db_path else "")

    @app.get("/ranks", response_model=None)
    def ranks(format: str = Query(default="")) -> Any:
        """Leaderboard page from the public $0 GET /v1/leaderboard (throttled, no token)."""
        leaderboard.refresh()
        snap = build_ranks(leaderboard, store.get_cursor()["company_id"])
        if format == "json":
            return HTMLResponse(board_json(snap), media_type="application/json")
        return HTMLResponse(render_ranks_html(snap), headers={"Cache-Control": "no-store"})

    @app.get("/exchange", response_model=None)
    def exchange_page(format: str = Query(default="")) -> Any:
        """ButtonsMissing Exchange: catalog of every listing + rentable base, trust scores, 5% house fee.
        Built from stored market snapshots only (no extra match-server calls, no writes)."""
        from .exchange import build_exchange, render_exchange_html, to_json
        x = build_exchange(store, store.get_cursor()["last_tick"])
        if format == "json":
            return HTMLResponse(to_json(x), media_type="application/json")
        return HTMLResponse(render_exchange_html(x), headers={"Cache-Control": "no-store"})

    @app.get("/exchange.json", response_model=None)
    def exchange_json() -> Any:
        from .exchange import build_exchange, to_json
        return HTMLResponse(to_json(build_exchange(store, store.get_cursor()["last_tick"])), media_type="application/json")

    @app.get("/exchange/quote", response_model=None)
    def exchange_quote(seller_id: str = Query(default=""), node_id: str = Query(default=""),
                       commodity: str = Query(default=""), quantity: float = Query(default=0.0),
                       seller_unit_price: float = Query(default=0.0), buyer_id: str = Query(default="<buyer company id>"),
                       help: int = Query(default=0)) -> Any:
        """Dealer quote for physical goods: two escrowed legs, buyer pays ask + 5%. Drafts only."""
        from .exchange import dealer_quote
        if help or not (seller_id and node_id and commodity):
            return {"usage": "/exchange/quote?seller_id=co-...&node_id=leo_return&commodity=lox&quantity=10&seller_unit_price=1200",
                    "note": "returns draft P2P contract actions; nothing is sent"}
        try:
            return dealer_quote(seller_id, node_id, commodity, quantity, seller_unit_price, buyer_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/exchange/house", dependencies=[Depends(verify_internal_key)])
    def exchange_set_house(offers: list[dict[str, Any]]) -> dict[str, Any]:
        """Operator sets our own products (e.g. equatorial pad slots, transfer plans)."""
        store.set_cache("exchange_house_offers", offers[:50])
        return {"ok": True, "house_offers": len(offers[:50])}

    @app.get("/exchange/accepts", dependencies=[Depends(verify_internal_key)])
    def exchange_accepts() -> dict[str, Any]:
        """Accept-rule mode, price book and the last decisions (operators only)."""
        from .accept import DEFAULT_MODE, price_book
        return {"mode": ((store.get_cache("exchange_accept_mode") or {}).get("data")) or DEFAULT_MODE,
                "price_book": {f"{k[0]}:{k[1]}": v for k, v in price_book(store).items()},
                "sold": ((store.get_cache("exchange_accept_sold") or {}).get("data")) or {},
                "decisions": (((store.get_cache("exchange_accept_log") or {}).get("data")) or [])[-20:]}

    @app.post("/exchange/accept-mode", dependencies=[Depends(verify_internal_key)])
    def exchange_accept_mode(mode: str = Query(...)) -> dict[str, Any]:
        if mode not in ("off", "shadow", "live"):
            raise HTTPException(status_code=400, detail="mode must be off|shadow|live")
        store.set_cache("exchange_accept_mode", mode)
        return {"ok": True, "mode": mode}

    @app.post("/exchange/verify", dependencies=[Depends(verify_internal_key)])
    def exchange_verify(company_ids: list[str]) -> dict[str, Any]:
        """Operator grants the 'verified' badge to sellers who agreed to the 5% introduction fee."""
        store.set_cache("exchange_verified_sellers", sorted(set(company_ids))[:200])
        return {"ok": True, "verified": len(set(company_ids))}

    @app.get("/status", response_model=None)
    def status(request: Request, format: str = Query(default=""), view: str = Query(default="floor")) -> Any:
        """Browsers (Accept: text/html) get the mission-control page; everything else gets JSON."""
        if format == "html" or (not format and "text/html" in request.headers.get("accept", "")):
            snapshot = snapshot_fn()
            return HTMLResponse(render_html(snapshot, view=view), headers={"Cache-Control": "no-store"})
        cursor = store.get_cursor()
        telem_entry = store.get_cache("latest_telemetry")
        telem = telem_entry["data"] if telem_entry else {}
        packet_counts = store.get_packet_counts()
        directive_counts = store.get_directive_counts()

        seconds_since_packet: float | None = None
        if ingestor_state.last_packet_monotonic is not None:
            seconds_since_packet = round(time.monotonic() - ingestor_state.last_packet_monotonic, 2)

        healthy = True
        if settings.has_spacerace_credentials and not ingestor_state.ws_connected and ingestor_state.reconnect_count > 3:
            healthy = False

        return {
            "healthy": healthy,
            "writer": writer_status(),
            "mode": ingestor_state.mode,
            "storage_backend": store.backend_name,
            "ws_connected": ingestor_state.ws_connected,
            "reconnect_count": ingestor_state.reconnect_count,
            "seconds_since_last_packet": seconds_since_packet,
            "stream_epoch": cursor["stream_epoch"],
            "last_seq": cursor["last_seq"],
            "last_tick": cursor["last_tick"],
            "eviction_gaps": cursor["eviction_gaps"],
            "company_id": cursor["company_id"],
            "home_spaceport_id": cursor["home_spaceport_id"] or telem.get("home_spaceport_id", ""),
            "cash_usd": telem.get("cash"),
            "home_weather": telem.get("home_weather"),
            "assembly_count": len(telem.get("assemblies") or []),
            "in_transit_count": telem.get("in_transit_count"),
            "packet_counts": packet_counts,
            "directives": directive_counts,
            "control_loop": {
                "active": control_state.active,
                "iterations": control_state.iterations,
                "dispatched_batches": control_state.dispatched_batches,
                "held_batches_last_tick": control_state.held_batches_last_tick,
                "last_error": control_state.last_error,
            },
            "last_ingestor_error": ingestor_state.last_error,
            "market_snapshot_counts": store.market_counts(),
            "mission_control": snapshot_fn(),
        }

    @app.get("/query/telemetry", dependencies=[Depends(verify_internal_key)])
    def query_telemetry() -> dict[str, Any]:
        return {
            "whoami": (store.get_cache("whoami") or {}).get("data"),
            "latest_telemetry": (store.get_cache("latest_telemetry") or {}).get("data"),
        }

    @app.get("/query/catalog", dependencies=[Depends(verify_internal_key)])
    def query_catalog() -> dict[str, Any]:
        cached = store.get_cache("catalog")
        if not cached:
            raise HTTPException(status_code=404, detail="Catalog not cached yet")
        return cached

    @app.get("/query/market", dependencies=[Depends(verify_internal_key)])
    def query_market(source: str, since_tick: int = Query(0, ge=0),
                     limit: int = Query(1, ge=1, le=100)) -> dict:
        if not settings.internal_api_key:
            raise HTTPException(503, "Market data requires internal authentication")
        rows = store.market_history(source, since_tick, limit)
        return {"count": len(rows), "stream_tick": store.get_cursor()["last_tick"], "snapshots": rows}

    @app.get("/query/nev", dependencies=[Depends(verify_internal_key)])
    def query_nev(since_tick: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100)) -> dict:
        """Every NEV component of our own leaderboard row over time (issue 98), from the $0 market history.
        residual = server NEV minus the sum of the parts; anything but 0 means a term we do not know about."""
        from astrokit.nev import NEV_ADD_FIELDS, NEV_SUB_FIELDS, nev_from_score

        if not settings.internal_api_key:
            raise HTTPException(503, "Market data requires internal authentication")
        company = store.get_cursor()["company_id"]
        fields = (*NEV_ADD_FIELDS, *NEV_SUB_FIELDS, "depot_inventory_value", "net_economic_value", "penalties", "dsn_downlink_cost",
                  "booster_recovered_count", "utility_revenue")
        samples = []
        for snap in store.market_history("leaderboard", since_tick, limit):
            row = next((r for r in snap["payload"]["leaderboard"] if r["score"].get("company_id") == company), None)
            if row:
                samples.append({"tick": snap["tick"], "rank": row.get("rank"), "residual": nev_from_score(row["score"])[1],
                                **{k: row["score"].get(k) for k in fields}})
        worst = max((abs(s["residual"] or 0.0) for s in samples), default=0.0)
        if worst > 0.01:
            log_event("economy", "nev_residual", level="warning", max_abs_residual=worst)
        return {"count": len(samples), "max_abs_residual": worst, "samples": samples}

    @app.get("/query/packets", dependencies=[Depends(verify_internal_key)])
    def query_packets(
        kind: str = Query(default=""),
        since_tick: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=1000),
    ) -> dict[str, Any]:
        rows = store.query_packets(kind=kind, since_tick=since_tick, limit=limit)
        return {"count": len(rows), "packets": rows}

    @app.get("/query/flights", dependencies=[Depends(verify_internal_key)])
    def query_flights(
        assembly_id: str = Query(default=""),
        outcome: str = Query(default=""),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        rows = store.query_flights(assembly_id=assembly_id, outcome=outcome, limit=limit)
        return {"count": len(rows), "flights": rows}

    @app.get("/query/flights/{flight_id}", dependencies=[Depends(verify_internal_key)])
    def query_flight_detail(flight_id: str) -> dict[str, Any]:
        detail = store.get_flight_detail(flight_id)
        if not detail:
            raise HTTPException(status_code=404, detail=f"Flight {flight_id} not found")
        return detail

    @app.get("/query/geoscans", dependencies=[Depends(verify_internal_key)])
    def query_geoscans(
        body_id: str = Query(default=""),
        limit: int = Query(default=200, ge=1, le=2000),
    ) -> dict[str, Any]:
        rows = store.query_geoscans(body_id=body_id, limit=limit)
        return {"count": len(rows), "cells": rows}

    @app.get("/query/assays", dependencies=[Depends(verify_internal_key)])
    def query_assays() -> dict[str, Any]:
        rows = store.query_assays()
        return {"count": len(rows), "assays": rows}

    @app.get("/query/receipts", dependencies=[Depends(verify_internal_key)])
    def query_receipts(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        rows = store.query_receipts(limit=limit)
        return {"count": len(rows), "receipts": rows}

    @app.get("/query/market/macro_trend", dependencies=[Depends(verify_internal_key)])
    def query_macro_trend(
        window_snapshots: int = Query(default=20, ge=2, le=1000, description="most recent macro snapshots to fit"),
    ) -> dict[str, Any]:
        rows = store.market_history("macro", 0, window_snapshots)
        return compute_macro_trend(rows)

    @app.get("/directives", dependencies=[Depends(verify_internal_key)])
    def list_directives(
        status_filter: str = Query(default="", alias="status"),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        rows = store.list_directives(status=status_filter, limit=limit)
        return {"count": len(rows), "directives": rows}

    def manual_review(request, steps, identifier):
        if identifier.startswith("swarm-"):
            raise HTTPException(403,"Reserved swarm ID")
        if not any(a.get("kind")=="launch_transit" for step in steps for a in step.get("actions",[])):
            return
        from .approvals import write_key
        from .audit import AuditLog
        write_key(request.headers.get("X-Swarm-Write-Key",""))
        actor=request.headers.get("X-Approver","").strip()
        if not actor:
            raise HTTPException(403,"Named launch approval required")
        AuditLog(store).append("operator","approval",dict(actor=actor,identifier=identifier,steps=steps))
        store.set_cache("manual_approval:"+identifier,dict(actor=actor,steps=steps,epoch=store.get_cursor()["stream_epoch"]))

    @app.post("/directives", dependencies=[Depends(verify_internal_key)])
    def enqueue_directive(req: DirectiveCreateRequest, request: Request) -> dict[str, Any]:
        manual_review(request,[{"actions":req.actions}],req.idempotency_key)
        record = store.enqueue_directive(
            idempotency_key=req.idempotency_key,
            actions=req.actions,
            mission_id=req.mission_id,
            step_name=req.step_name,
            min_tick=req.min_tick,
            require_weather=req.require_weather,
            require_assembly_id=req.require_assembly_id,
            require_link_tier=req.require_link_tier,
        )
        return {"ok": True, "directive": record}

    missions = MissionEngine(store)  # stateless view over the missions tables; the control loop advances them

    from .approvals import routes
    routes(app,store,missions)

    def blocked_payload(req: MissionCreateRequest) -> str:
        # Include missions created before payload locks were introduced.
        for mission in missions.list_missions("BLOCKED"):
            prior = mission["spec"]
            if (mission["mission_id"] != req.mission_id and prior.get("name") == "orbit-payload"
                    and any(req.spec.get(k) and prior.get(k) == req.spec[k] for k in ("assembly_id", "kit_label"))):
                return f"Blocked payload mission {mission['mission_id']} requires operator review"
        return ""

    @app.post("/missions", dependencies=[Depends(verify_internal_key)])
    def create_mission(req: MissionCreateRequest, request: Request) -> dict[str, Any]:
        if req.spec.get("name") == "orbit-payload":
            from .payload_review import review

            problems = review(store, req.spec)
            if problems:
                raise HTTPException(status_code=422, detail="; ".join(problems))
            if conflict := blocked_payload(req):
                raise HTTPException(409, conflict)
            # Atomic (insert-if-absent lock rows): no two active payload missions for one launcher or kit.
            for key in (f"payload_lock:asm:{req.spec.get('assembly_id')}", f"payload_lock:kit:{req.spec.get('kit_label')}"):
                holder = missions.claim_lock(key, req.mission_id)
                if holder != req.mission_id:
                    raise HTTPException(409, f"payload mission {holder} is already active for this assembly/kit")
        previous = missions.get_mission(req.mission_id)
        if previous and previous["spec"] != req.spec:
            raise HTTPException(409, "Mission ID already used for a different spec")
        manual_review(request,req.spec.get("steps",[]),req.mission_id)
        try:
            return {"ok": True, "mission": missions.create_mission(req.mission_id, req.spec)}
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/missions", dependencies=[Depends(verify_internal_key)])
    def list_missions(status: str = "") -> dict[str, Any]:
        rows = missions.list_missions(status.upper())
        return {"count": len(rows), "missions": rows}

    @app.post("/missions/preflight", dependencies=[Depends(verify_internal_key)])
    def preflight(req: MissionCreateRequest) -> dict[str, Any]:
        """Validate a simulated payload mission without creating, approving or enqueueing it."""
        from .payload_review import review
        from .gate import stopped
        from .control_loop import ControlLoop

        problems = review(store, req.spec)
        if not problems:
            pulse = (store.get_cache("latest_telemetry") or {}).get("data")
            launch = next(s for s in req.spec["steps"] if s["name"] == "launch")
            good, reason = ControlLoop.is_directive_ready(launch, pulse)
            if not good:
                problems.append(reason)
        if stopped(store) or not writer_status()["holder"]:
            problems.append("Writer unavailable or paused")
        if not os.environ.get("SWARM_WRITE_KEY"):
            problems.append("Approval key unavailable")
        if conflict := blocked_payload(req):
            problems.append(conflict)
        if missions.get_mission(req.mission_id):
            problems.append("Mission already present")
        if store.get_directive_counts().get("PENDING",0) or missions.list_missions("RUNNING"):
            problems.append("Existing work requires review")
        return {"checks_passed":not problems, "problems": problems, "writer":writer_status(),
                "tick":store.get_cursor()["last_tick"], "approved":False, "submitted":False}

    @app.get("/missions/{mission_id}", dependencies=[Depends(verify_internal_key)])
    def get_mission(mission_id: str) -> dict[str, Any]:
        m = missions.get_mission(mission_id)
        if m is None:
            raise HTTPException(status_code=404, detail="unknown mission")
        return {"mission": m, "verifications": missions.verifications(mission_id)}

    @app.post("/missions/{mission_id}/steps/{step_index}/approve", dependencies=[Depends(verify_internal_key)])
    def approve_mission_step(mission_id: str, step_index: int, request: Request, chain: bool = False) -> dict[str, Any]:
        """Named human approval of one step's exact resolved actions (steps with `approval: true`)."""
        from .approvals import write_key

        write_key(request.headers.get("X-Swarm-Write-Key", ""))
        actor = request.headers.get("X-Approver", "").strip()
        if not actor:
            raise HTTPException(status_code=403, detail="Named step approval required (X-Approver)")
        try:
            return {"ok": True, "approval": missions.approve_step(mission_id, step_index, actor, chain=chain)}
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/missions/{mission_id}/captures/{var}/confirm", dependencies=[Depends(verify_internal_key)])
    def confirm_capture(mission_id: str, var: str, request: Request, value: str) -> dict[str, Any]:
        """Named human accepts a rejected capture's exact id (never the launcher); next steps need explicit approval."""
        from .approvals import write_key

        write_key(request.headers.get("X-Swarm-Write-Key", ""))
        actor = request.headers.get("X-Approver", "").strip()
        if not actor:
            raise HTTPException(status_code=403, detail="Named confirmation required (X-Approver)")
        try:
            return {"ok": True, "confirmed": missions.confirm_capture(mission_id, var, value, actor)}
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/missions/{mission_id}/unblock", dependencies=[Depends(verify_internal_key)])
    def unblock_mission(mission_id: str) -> dict[str, Any]:
        if missions.get_mission(mission_id) is None:
            raise HTTPException(status_code=404, detail="unknown mission")
        missions.unblock(mission_id)
        return {"ok": True}

    return app


DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Space Race · Ground Segment Mission Control</title>
  <style>
    :root { --bg:#07090e; --card:#10141f; --line:#1f273a; --fg:#e8ecf4; --mut:#8c96ab; --amber:#f4c554; --green:#34d399; --red:#f87171; --blue:#60a5fa; }
    * { box-sizing:border-box; margin:0; padding:0; }
    body { font:14px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--fg); padding:24px; max-width:1280px; margin:0 auto; }
    header { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; padding-bottom:16px; border-bottom:1px solid var(--line); margin-bottom:20px; }
    h1 { font-size:20px; font-weight:650; letter-spacing:-0.02em; }
    .links a { color:var(--blue); text-decoration:none; margin-left:14px; font-size:13px; }
    .links a:hover { text-decoration:underline; }
    .badge { display:inline-block; padding:3px 10px; border-radius:999px; font-size:12px; font-weight:600; text-transform:uppercase; }
    .ok { background:rgba(52,211,153,.15); color:var(--green); border:1px solid rgba(52,211,153,.35); }
    .warn { background:rgba(244,197,84,.15); color:var(--amber); border:1px solid rgba(244,197,84,.35); }
    .bad { background:rgba(248,113,113,.15); color:var(--red); border:1px solid rgba(248,113,113,.35); }
    .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:14px; margin-bottom:20px; }
    .card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }
    .label { font-size:11px; text-transform:uppercase; letter-spacing:.07em; color:var(--mut); margin-bottom:4px; }
    .val { font:600 20px/1.2 ui-monospace,SFMono-Regular,Consolas,monospace; }
    .sub { font-size:12px; color:var(--mut); margin-top:4px; }
    .cols { display:grid; grid-template-columns:1fr 1fr; gap:16px; }
    @media (max-width:860px) { .cols { grid-template-columns:1fr; } }
    h2 { font-size:14px; text-transform:uppercase; letter-spacing:.06em; color:var(--mut); margin-bottom:10px; }
    table { width:100%; border-collapse:collapse; font-size:13px; }
    th, td { text-align:left; padding:7px 8px; border-bottom:1px solid var(--line); }
    th { color:var(--mut); font-weight:500; font-size:12px; }
    .mono { font-family:ui-monospace,SFMono-Regular,Consolas,monospace; font-size:12px; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>Space Race · Ground Segment Mission Control</h1>
      <div class="sub" id="subtitle">Connecting to ground segment...</div>
    </div>
    <div class="links">
      <span id="health-badge" class="badge warn">LOADING</span>
      <a href="/status" target="_blank">/status JSON ↗</a>
      <a href="/docs" target="_blank">Interactive API (/docs) ↗</a>
    </div>
  </header>

  <div class="grid">
    <div class="card"><div class="label">Stream Cursor</div><div class="val" id="cursor">—</div><div class="sub" id="lag">epoch —</div></div>
    <div class="card"><div class="label">Current Tick</div><div class="val" id="tick">—</div><div class="sub" id="gaps">eviction gaps: 0</div></div>
    <div class="card"><div class="label">Company Cash</div><div class="val" id="cash">—</div><div class="sub" id="company">awaiting match token</div></div>
    <div class="card"><div class="label">Home Spaceport & Weather</div><div class="val" id="weather">—</div><div class="sub" id="spaceport">—</div></div>
    <div class="card"><div class="label">1s Control Loop</div><div class="val" id="ctrl">—</div><div class="sub" id="ctrl-sub">—</div></div>
  </div>

  <div class="cols">
    <div class="card">
      <h2>Recent Action Receipts</h2>
      <table><thead><tr><th>Tick</th><th>Status</th><th>Summary</th></tr></thead><tbody id="receipts"><tr><td colspan="3" class="sub">No receipts yet</td></tr></tbody></table>
    </div>
    <div class="card">
      <h2>Recent Flights & Packet Counts</h2>
      <table><thead><tr><th>Tick</th><th>Assembly / Phase</th><th>Outcome</th></tr></thead><tbody id="flights"><tr><td colspan="3" class="sub">No flights yet</td></tr></tbody></table>
      <h2 style="margin-top:16px">Ingested Stream Packets by Kind</h2>
      <table><thead><tr><th>Packet Kind</th><th>Count</th></tr></thead><tbody id="packets"><tr><td colspan="2" class="sub">0 packets</td></tr></tbody></table>
    </div>
  </div>

  <div class="card" style="margin-top:16px">
    <h2>Market Data Recorder (public $0 endpoints)</h2>
    <div class="sub" id="mkt-sub" style="margin-bottom:8px">—</div>
    <div class="cols">
      <table><thead><tr><th>Source</th><th>Snapshots</th></tr></thead><tbody id="mkt-counts"><tr><td colspan="2" class="sub">No snapshots yet</td></tr></tbody></table>
      <table><thead><tr><th>Sector</th><th>Clearing price</th><th>Price slope/tick</th><th>Saturation</th><th>Sat. slope/tick</th></tr></thead><tbody id="mkt-trend"><tr><td colspan="5" class="sub">No macro trend yet</td></tr></tbody></table>
    </div>
  </div>

  <script>
    const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    async function refresh() {
      try {
        const [st, fd] = await Promise.all([fetch('/status').then(r=>r.json()), fetch('/public/feed').then(r=>r.json())]);
        const b = document.getElementById('health-badge');
        if (st.mode === 'standby_awaiting_credentials') {
          b.className = 'badge warn'; b.textContent = 'STANDBY (AWAITING 10:30 TOKEN)';
        } else if (st.healthy && st.ws_connected) {
          b.className = 'badge ok'; b.textContent = 'LIVE · WS CONNECTED';
        } else {
          b.className = 'badge bad'; b.textContent = st.ws_connected ? 'DEGRADED' : 'RECONNECTING';
        }
        document.getElementById('subtitle').textContent = `Backend: ${st.storage_backend} · Updated ${new Date().toLocaleTimeString()}`;
        document.getElementById('cursor').textContent = `seq ${st.last_seq}`;
        document.getElementById('lag').textContent = `epoch ${st.stream_epoch} · last pkt: ${st.seconds_since_last_packet ?? '—'}s ago`;
        document.getElementById('tick').textContent = st.last_tick;
        document.getElementById('gaps').textContent = `eviction gaps: ${st.eviction_gaps} · reconnects: ${st.reconnect_count}`;
        document.getElementById('cash').textContent = st.cash_usd != null ? ('$' + Number(st.cash_usd).toLocaleString()) : '—';
        document.getElementById('company').textContent = `${st.company_id || 'no company_id yet'} · assemblies: ${st.assembly_count}`;
        const w = st.home_weather;
        document.getElementById('weather').textContent = w ? String(w.clearance).toUpperCase() : '—';
        document.getElementById('spaceport').textContent = st.home_spaceport_id || '—';
        const cl = st.control_loop || {};
        document.getElementById('ctrl').textContent = `${cl.dispatched_batches ?? 0} sent`;
        document.getElementById('ctrl-sub').textContent = `held: ${cl.held_batches_last_tick ?? 0} · loops: ${cl.iterations ?? 0}`;

        const pkEntries = Object.entries(st.packet_counts || {});
        document.getElementById('packets').innerHTML = pkEntries.length
          ? pkEntries.map(([k,v]) => `<tr><td class="mono">${esc(k)}</td><td class="mono">${v}</td></tr>`).join('')
          : '<tr><td colspan="2" class="sub">No packets ingested yet</td></tr>';

        const mc0 = st.market_snapshot_counts || {};
        document.getElementById('mkt-sub').textContent = `recorded sources: ${Object.keys(mc0).length} · ~1 request / 2 ticks, each source every ${Object.keys(mc0).length ? 14 : '—'} ticks`;
        const mc = Object.entries(mc0);
        document.getElementById('mkt-counts').innerHTML = mc.length
          ? mc.map(([k,v]) => `<tr><td class="mono">${esc(k)}</td><td class="mono">${v}</td></tr>`).join('')
          : '<tr><td colspan="2" class="sub">No snapshots yet</td></tr>';
        const fmt = (x, d=4) => (x == null ? '—' : Number(x).toFixed(d));
        const mt = Object.entries((fd.macro_trend || {}).sectors || {});
        document.getElementById('mkt-trend').innerHTML = mt.length
          ? mt.map(([sid, m]) => `<tr><td class="mono">${esc(sid)}</td><td class="mono">${fmt(m.clearing_price.latest, 2)}</td><td class="mono">${fmt(m.clearing_price.slope_per_tick)}</td><td class="mono">${fmt(m.saturation.latest)}</td><td class="mono">${fmt(m.saturation.slope_per_tick, 5)}</td></tr>`).join('')
          : '<tr><td colspan="5" class="sub">No macro trend yet</td></tr>';

        const recs = fd.recent_receipts || [];
        document.getElementById('receipts').innerHTML = recs.length
          ? recs.map(r => `<tr><td class="mono">${r.tick}</td><td><span class="badge ${r.ok?'ok':'bad'}">${r.ok?'OK':'ERR'}</span></td><td>${esc(r.summary)}</td></tr>`).join('')
          : '<tr><td colspan="3" class="sub">No action receipts yet</td></tr>';

        const fls = fd.recent_flights || [];
        document.getElementById('flights').innerHTML = fls.length
          ? fls.map(f => `<tr><td class="mono">${f.tick}</td><td class="mono">${esc(f.assembly_id)} (${esc(f.phase)})</td><td><span class="badge ${f.outcome==='success'?'ok':'bad'}">${esc(f.outcome)}</span></td></tr>`).join('')
          : '<tr><td colspan="3" class="sub">No flights logged yet</td></tr>';
      } catch (e) {
        document.getElementById('subtitle').textContent = 'Connection error: ' + e;
      }
    }
    refresh();
    setInterval(refresh, 2000);
  </script>
</body>
</html>
"""

