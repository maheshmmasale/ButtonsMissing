"""HTTP /status endpoint for floor judging and $0-DSN team query + directive API."""

from __future__ import annotations

import time
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from .config import Settings
from .control_loop import ControlLoopRuntimeState
from .db import GroundStore
from .ingestor import IngestorRuntimeState
from .market_trend import compute_macro_trend
from .market_poller import MarketPollerRuntimeState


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
    market_state: MarketPollerRuntimeState | None = None,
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
            "macro_trend": compute_macro_trend(store.query_market_snapshots(source="macro", limit=20)),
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

    @app.get("/status")
    def status() -> dict[str, Any]:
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
            "market_poller": {
                "snapshot_counts": store.get_market_snapshot_counts(),
                "polls": market_state.polls if market_state else 0,
                "last_polled_tick": market_state.last_polled_tick if market_state else None,
                "errors": market_state.errors if market_state else 0,
                "rate_limited": market_state.rate_limited if market_state else 0,
                "last_error": market_state.last_error if market_state else "",
            },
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

    @app.get("/query/market", dependencies=[Depends(verify_internal_key)])
    def query_market(
        source: str = Query(default="", description="macro|rfps|listings|leaderboard|comms|orderbook|contracts"),
        since_tick: int = Query(default=0, ge=0),
        limit: int = Query(default=100, ge=1, le=1000),
    ) -> dict[str, Any]:
        rows = store.query_market_snapshots(source=source, since_tick=since_tick, limit=limit)
        return {"count": len(rows), "counts_by_source": store.get_market_snapshot_counts(), "snapshots": rows}

    @app.get("/query/market/latest", dependencies=[Depends(verify_internal_key)])
    def query_market_latest() -> dict[str, Any]:
        latest: dict[str, Any] = {}
        for src in ("macro", "rfps", "listings", "leaderboard", "comms", "orderbook", "contracts"):
            rows = store.query_market_snapshots(source=src, limit=1)
            if rows:
                latest[src] = rows[0]
        return {"latest": latest}

    @app.get("/query/market/macro_trend", dependencies=[Depends(verify_internal_key)])
    def query_macro_trend(
        window_snapshots: int = Query(default=20, ge=2, le=1000, description="most recent macro snapshots to fit"),
    ) -> dict[str, Any]:
        rows = store.query_market_snapshots(source="macro", limit=window_snapshots)
        return compute_macro_trend(rows)

    @app.get("/directives", dependencies=[Depends(verify_internal_key)])
    def list_directives(
        status_filter: str = Query(default="", alias="status"),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        rows = store.list_directives(status=status_filter, limit=limit)
        return {"count": len(rows), "directives": rows}

    @app.post("/directives", dependencies=[Depends(verify_internal_key)])
    def enqueue_directive(req: DirectiveCreateRequest) -> dict[str, Any]:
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

        const mp = st.market_poller || {};
        document.getElementById('mkt-sub').textContent =
          `polls: ${mp.polls ?? 0} · last tick: ${mp.last_polled_tick ?? '—'} · errors: ${mp.errors ?? 0} · rate-limited (429): ${mp.rate_limited ?? 0}` + (mp.last_error ? ` · last error: ${mp.last_error}` : '');
        const mc = Object.entries(mp.snapshot_counts || {});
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

