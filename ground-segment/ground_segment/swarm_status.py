"""Read-only decision views. Expose only selected fields, never raw audit payloads."""

import hmac
import json
from html import escape

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse

from .budget import MICRO, TEAM_USD
from .gate import stopped
from .status import redact


def decision(row):
    record = json.loads(row["record_json"])
    summary = record["summary"]
    specialists = record.get("specialists") or {}
    call = record.get("model_call") or {}
    usage = call.get("usage", {})
    return {
        "tick": int(summary["tick"]),
        "at": row["ts"],
        "choice": redact(record["decision"]["choice"], 40),
        "reason": redact(record["decision"]["reason"], 24),
        "result": redact(record["result"], 16),
        "baseline": redact(summary.get("margin_baseline") or "WAIT", 40),
        "candidates": [redact(p["id"], 40) for p in summary.get("proposals", [])],
        "events": [redact(e, 24) for e in summary.get("events", [])],
        "claude": bool(call),
        "cache_read": usage.get("cache_read_input_tokens", 0),
        "cache_write": usage.get("cache_creation_input_tokens", 0),
        "grounded": bool(specialists.get("grounded")),
        "vetoes": [redact(v.get("id"), 40) for v in specialists.get("vetoed", [])],
        "generated": {
            redact(k, 30): len(v) for k, v in specialists.get("generated", {}).items()
        },
    }


def snapshot(store, limit=10):
    config = (store.get_cache("swarm_runtime") or {}).get("data", {})
    rows = []
    if config:
        rows = store._fetchall(
            "SELECT ts,record_json FROM agent_audit WHERE kind='decision' ORDER BY audit_id DESC LIMIT ?",
            (limit,),
        )
    return {
        "mode": config.get("mode", "off"),
        "tick": store.get_cursor()["last_tick"],
        "spent": (store.get_cache("swarm_spend") or {}).get("data", 0) / MICRO,
        "cap": config.get("cap", 0),
        "team_budget": TEAM_USD,
        "external_usd": max(float(config.get("external_floor", 0)),
                            float((store.get_cache("swarm_external_usd") or {}).get("data", 0))),
        "paused": stopped(store),
        "decisions": [decision(r) for r in rows],
    }


def history_route(app, store, key):
    @app.get("/swarm")
    def history(limit: int = Query(10, ge=1, le=50), x_internal_key: str = Header("")):
        if (
            not key
            or key == "placeholder"
            or not hmac.compare_digest(key.encode(), x_internal_key.encode())
        ):
            raise HTTPException(401, "Internal key required")
        return snapshot(store, limit)


def panel(data):
    if not data:
        return ""
    latest = next(iter(data["decisions"]), None)
    mode = escape(data["mode"].upper())
    details = "Awaiting first decision"
    if latest:
        d = latest
        details = f"""Tick {d["tick"]} · {escape(d["choice"])} / {escape(d["reason"])} · {escape(d["result"])}
        <br>Offered {escape(", ".join(d["candidates"]) or "none")} · Margin baseline {escape(d["baseline"])}
        <br>Flight hold {"on" if d["grounded"] else "off"} · Vetoes {escape(", ".join(d["vetoes"]) or "none")}
        <br>Cache {d["cache_read"]} read / {d["cache_write"]} written"""
    return f"""<section><h2>Strategic layer · {mode}</h2>
    <div class="s">Async 60 s heartbeat → typed proposal → gate → 1 s control loop</div>
    <p>{details}</p><div class="s">Worker pause {"on" if data["paused"] else "off"} ·
    ${data["spent"]:.4f} / ${data["cap"]:g} worker cap · ${TEAM_USD} team budget</div></section>"""


def page(data):
    rows = data["decisions"]
    latest = rows[0] if rows else None
    history = "".join(
        f"""<tr><td>{d["tick"]}</td><td>{escape(", ".join(d["events"]))}</td>
        <td>{escape(", ".join(d["candidates"]) or "None")}</td><td>{escape(d["choice"])}</td>
        <td>{escape(d["reason"])}</td><td>{"Claude" if d["claude"] else "Rules"}</td></tr>"""
        for d in rows
    )
    agents = "".join(
        f"<div>{escape(name.replace('_', ' ').title())}<b>{count}</b></div>"
        for name, count in (latest or {}).get("generated", {}).items()
    )
    age = data["tick"] - latest["tick"] if latest else None
    notice = (
        "No recent decision"
        if age is None or not 0 <= age <= 32
        else f"Last decision {age} ticks ago"
    )
    return f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
    <meta http-equiv="refresh" content="15"><title>ButtonsMissing · Swarm decisions</title>
    <style>
    *{{box-sizing:border-box}} body{{background:#081321;color:#eef5ff;font:16px/1.6 system-ui;margin:0}}
    main{{max-width:1100px;margin:auto;padding:4vw}}header,.agents,.line{{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap}}
    header,th,.line{{font:13px monospace;letter-spacing:1px;color:#9cbbd6}}h1{{font-size:clamp(32px,5vw,54px);letter-spacing:-.045em;line-height:1.1;margin:32px 0 14px}}
    h2{{font-size:18px;margin:0 0 8px}}section,.agents div{{background:#102337;border:1px solid #264258;border-radius:12px;padding:20px;overflow-wrap:anywhere}}
    section{{margin:24px 0}} .agents div{{flex:1 1 145px;font-size:14px;padding:14px}}b{{display:block;font:26px monospace;margin-top:10px}}
    .s,small{{color:#acc4db}} strong,b,td:nth-child(4),header span{{color:#77ebce}}
    table{{border-collapse:collapse;width:100%;text-align:left;font-size:14px}}td,th{{padding:12px 8px;border-bottom:1px solid #284053}}
    .scroll{{overflow:auto}}td{{white-space:nowrap}}h3{{margin:30px 0 10px}}p{{margin:14px 0}}
    </style><main><header>BUTTONSMISSING / MISSION CONTROL <a style="color:#77ebce" href="/chat">Team chat ↗</a> <span>SHADOW · TICK {data["tick"]}</span></header>
    <h1>Swarm decisions</h1><div class="line">{notice} <span>Observation only · No game commands</span></div>
    {panel(data)}<h3>Proposals by specialist</h3><div class="agents">{agents or "Waiting for specialists"}</div>
    <h3>Decision history</h3><div class="scroll"><table><thead><tr><th>Tick</th><th>Trigger</th><th>Offered</th><th>Choice</th><th>Reason</th><th>Source</th></tr></thead>
    <tbody>{history}</tbody></table></div><p><small>Updates every 15 seconds. Cost is the worker estimate including outstanding reservations. Team spending is tracked separately.</small></p></main></html>"""


def observer_app(store, key, model=None, ready=lambda: False):
    from .team import routes as team_routes

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    history_route(app, store, key)
    from .approvals import routes

    routes(app, store)
    team_routes(app, store, model, ready)

    @app.get("/status")
    def status():
        return HTMLResponse(
            page(snapshot(store)),
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
            },
        )

    return app
