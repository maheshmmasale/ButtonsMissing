"""Read-only portal for the autonomous company org: snapshot (JSON-safe, redacted) + one HTML page + FastAPI app.

Nothing here writes to the org store or the game. Raw message bodies and drafted actions never leave this module:
the feed carries one short derived sentence per message and decisions carry only an action count.
"""

from __future__ import annotations

import json

import html
import math
import re
from typing import Any, Callable

from . import capabilities, charters

MATCH_END_TICK = 10080
MAX_STR = 240
FEED_LIMIT = 40
DECISION_LIMIT = 20
PER_AGENT_LIMIT = 5
REDACTED = "[redacted]"

TITLES = {
    "ceo": "CEO", "vp_launch": "VP Launch & Flight", "vp_orbital": "VP Orbital Assets",
    "vp_markets": "VP Markets & Sales", "cfo": "CFO", "vp_infra": "VP Infra & Platform Engineering",
    "vp_ventures": "VP New Ventures",
}
COMPANY_KEYS = ("tick", "ticks_left", "nev", "rank", "teams", "cash", "orbit_achieved", "revenue_per_tick")
MEMO_KEYS = ("p_success", "value_success", "value_loss", "cost_usd", "expected_earnings", "delta_nev", "verdict",
             "ceo_override", "base_delta_nev", "incentive_usd", "revision")
CLOSED_TASK_STATUSES = {"done", "closed", "cancelled", "canceled", "complete", "completed", "failed", "dropped"}
APPROVED_STATUSES = ("approved", "approved_override")  # scoring.decide: a logged CEO override still approves
REJECTED_STATUSES = ("rejected", "vetoed")  # a standing CFO veto is a rejection
DELTA_NEV_RULE = ("ΔNEV = P(success) × value if it works − (1 − P(success)) × value lost if it fails "
                  "− cost + expected earnings to match end (tick 10,080)")
SHADOW_BADGE = "SHADOW MODE: decisions are recorded, nothing is sent to the game"

# ---- redaction / sanitising ----
_SECRET_PATTERNS = [
    re.compile(r"sk-ant-[A-Za-z0-9_\-]+"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bsr-[A-Za-z0-9_\-]{6,}"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}(?:\.[A-Za-z0-9_\-]+)?"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/\-]{8,}=*"),
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
]
_SECRET_ASSIGN = re.compile(r"(?i)\b(api[_-]?key|secret|password|passwd|token|authorization)\b(\s*[:=]\s*)\S+")
_SECRET_KEY_NAME = re.compile(r"(?i)(api[_-]?key|secret|password|passwd|credential|authorization|^token$|_token$)")


def redact(text: str) -> str:
    """Replace anything that looks like a credential, then cap the length."""
    for pat in _SECRET_PATTERNS:
        text = pat.sub(REDACTED, text)
    text = _SECRET_ASSIGN.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
    return text if len(text) <= MAX_STR else text[:MAX_STR - 1] + "…"


def _clean(value: Any) -> Any:
    """Recursively make a value JSON-serializable, redacted and length-capped."""
    if value is None or isinstance(value, bool) or isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            key = redact(str(k))
            out[key] = REDACTED if isinstance(v, str) and _SECRET_KEY_NAME.search(str(k)) else _clean(v)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_clean(v) for v in value]
    try:  # Decimal and friends from PostgreSQL
        f = float(value)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return redact(str(value))


def _f(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


# ---- formatting ----
def fmt_money(value: Any) -> str:
    """$1.23M / $45.0k / $812 / $0.42; 'n/a' when unknown."""
    v = _f(value)
    if v is None:
        return "n/a"
    sign, a = ("-" if v < 0 else ""), abs(v)
    if a >= 1e9:
        return f"{sign}${a / 1e9:.2f}B"
    if a >= 1e6:
        return f"{sign}${a / 1e6:.2f}M"
    if a >= 1e3:
        return f"{sign}${a / 1e3:.1f}k"
    if a >= 100 or a == int(a):
        return f"{sign}${a:.0f}"
    return f"{sign}${a:.2f}"


def _fmt_val(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        if value == int(value) and abs(value) < 1e15:
            return f"{int(value):,}"
        return f"{value:,.0f}" if abs(value) >= 1000 else f"{value:.3g}"
    if isinstance(value, dict):
        return f"{{{len(value)} fields}}"
    if isinstance(value, (list, tuple)):
        return f"[{len(value)} items]"
    return str(value)


def _kv(value: Any, limit: int = 6) -> str:
    """Compact 'k=v, k=v' for small arg/result dicts; nested values are only counted, never expanded."""
    if isinstance(value, dict):
        parts = [f"{k}={_fmt_val(v)}" for k, v in list(value.items())[:limit]]
        if len(value) > limit:
            parts.append(f"+{len(value) - limit} more")
        return ", ".join(parts)
    return "" if value is None else _fmt_val(value)


def _title(agent: str, charter: dict | None = None) -> str:
    return (charter or {}).get("title") or TITLES.get(agent) or agent.replace("_", " ").title().replace("Vp ", "VP ")


# ---- feed summaries (never the raw body) ----
def summarize_message(type_: str, body: Any) -> str:
    b = body if isinstance(body, dict) else {}
    if type_ == "goal":
        s = str(b.get("objective") or "goal")
        if b.get("kpi") or b.get("target") is not None:
            s += f": target {b.get('kpi') or ''} {_fmt_val(b.get('target')) if b.get('target') is not None else ''}".rstrip()
        if b.get("deadline_tick") is not None:
            s += f" by tick {_fmt_val(b.get('deadline_tick'))}"
        return s
    if type_ == "report":
        risk = b.get("top_risk")
        return f"status {b.get('status') or 'unknown'}" + (f"; top risk: {risk}" if risk else "; no top risk")
    if type_ in ("service_request", "service_response"):
        iface = str(b.get("interface") or "service")
        keys = ("args", "in", "params") if type_ == "service_request" else ("result", "out", "response")
        payload = next((b[k] for k in keys if b.get(k) is not None), None)
        if payload is None:
            payload = {k: v for k, v in b.items() if k != "interface"}
        text = _kv(payload)
        return f"{iface}({text})" if type_ == "service_request" else f"{iface} → {text or 'no result'}"
    if type_ == "decision_memo":
        s = f"{b.get('title') or 'decision'}: ΔNEV {fmt_money(b.get('delta_nev'))}"
        return s + (f", verdict {b.get('verdict')}" if b.get("verdict") else "")
    if type_ == "alert":
        return f"{b.get('severity') or 'info'}: {b.get('summary') or b.get('kind') or 'alert'}"
    return f"{type_ or 'message'} ({len(b)} fields)"


# ---- snapshot ----
def _count(org: Any, table: str, where: str = "", params: tuple = (), fallback: Callable[[], int] | None = None) -> int:
    try:
        row = org.db._fetchone(f"SELECT COUNT(*) AS n FROM {table}" + (f" WHERE {where}" if where else ""), params)
        return int(row["n"])
    except Exception:
        return fallback() if fallback else 0


def _count_status(org: Any, statuses: tuple) -> int:
    return _count(org, "org_decisions", "status IN (" + ",".join("?" * len(statuses)) + ")", statuses,
                  lambda: sum(len(org.decisions(limit=100000, status=s)) for s in statuses))


def _by(rows: list[dict], key: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for r in rows:
        out.setdefault(str(r.get(key)), []).append(r)
    return out


def _decision(d: dict) -> dict:
    memo = d.get("memo") if isinstance(d.get("memo"), dict) else {}
    slim = {k: memo.get(k) for k in MEMO_KEYS}
    if slim["expected_earnings"] is None:
        slim["expected_earnings"] = memo.get("expected_earnings_to_match_end")
    if slim["cost_usd"] is None:
        slim["cost_usd"] = memo.get("cost", d.get("cost_usd"))
    if slim["delta_nev"] is None:
        slim["delta_nev"] = d.get("delta_nev")
    actions = d.get("actions")
    return {
        "decision_id": d.get("decision_id"), "tick": d.get("tick"), "at": d.get("created_at"), "proposer": d.get("proposer"),
        "title": d.get("title"), "kind": d.get("kind"), "cost_usd": d.get("cost_usd"), "delta_nev": d.get("delta_nev"),
        "status": d.get("status"), "approvers": list(d.get("approvers") or []),
        "votes": d.get("votes") if isinstance(d.get("votes"), dict) else {},
        "memo": slim, "n_actions": len(actions) if isinstance(actions, (list, tuple, dict)) else 0,
    }


def snapshot(org, facts: dict, mode: str = "shadow", loop: dict | None = None) -> dict:
    """Everything the portal shows, as JSON-serializable, redacted, length-capped data."""
    facts = facts or {}
    company = {k: facts.get(k) for k in COMPANY_KEYS}
    if company["ticks_left"] is None and _f(company["tick"]) is not None:
        company["ticks_left"] = max(0, MATCH_END_TICK - int(company["tick"]))

    goals = org.goals()
    tasks = [t for t in org.tasks(limit=1000) if str(t.get("status") or "open").lower() not in CLOSED_TASK_STATUSES]
    attention = org.attention()
    reports = org.latest_reports()
    goals_by, tasks_by, attention_by = _by(goals, "owner"), _by(tasks, "org"), _by(attention, "org")

    cfg = charters.load()
    org_rows, access = [], {}
    for agent in charters.agents():
        c = charters.charter(agent)
        rep = reports.get(agent) or {}
        status = str(rep.get("status") or "").lower()
        access[agent] = list(c.get("reads") or [])
        org_rows.append({
            "agent": agent, "title": _title(agent, c), "reports_to": c.get("reports_to"), "mission": c.get("mission"),
            "kpi_names": list(c.get("kpis") or []), "decides_alone": list(c.get("decides_alone") or []),
            "status": status if status in ("green", "amber", "red") else "unknown",
            "report_tick": rep.get("tick"),
            "kpis": rep.get("kpis") if isinstance(rep.get("kpis"), dict) else {},
            "top_risk": rep.get("top_risk") or "",
            "goals": [{k: g.get(k) for k in ("objective", "kpi", "target", "deadline_tick", "budget_usd", "set_by")}
                      for g in goals_by.get(agent, [])],
            "open_attention": [{k: a.get(k) for k in ("severity", "kind", "summary", "tick")}
                               for a in attention_by.get(agent, [])[:PER_AGENT_LIMIT]],
            "open_tasks": [{k: t.get(k) for k in ("title", "assignee", "due_tick", "status")}
                           for t in tasks_by.get(agent, [])[:PER_AGENT_LIMIT]],
        })

    caps = {a: [{k: c.get(k) for k in ("capability", "status", "evidence", "issue")} for c in capabilities.for_agent(a)]
            for a in charters.agents()}
    backlog = [{"title": t.get("title"), "due_tick": t.get("due_tick"), "status": t.get("status"),
                "reason": (t.get("detail") or {}).get("reason", "")}
               for t in tasks_by.get("vp_infra", []) if str(t.get("task_id") or "").startswith("build:")]

    feed = [{"tick": m.get("tick"), "at": m.get("created_at"), "type": m.get("type"), "sender": m.get("sender"), "recipient": m.get("recipient"),
             "summary": summarize_message(str(m.get("type") or ""), m.get("body"))}
            for m in org.messages(limit=FEED_LIMIT)]
    decisions = [_decision(d) for d in org.decisions(limit=DECISION_LIMIT)]

    snap = {
        "company": company, "mode": mode, "loop": dict(loop or {}),
        "org": org_rows, "feed": feed, "decisions": decisions,
        "capabilities": caps, "capability_summary": capabilities.summary(), "build_backlog": backlog,
        "access_matrix": access, "sharing_rules": list(cfg.get("sharing_rules") or []),
        "counts": {
            "goals": len(goals), "open_tasks": len(tasks), "open_attention": len(attention),
            "messages": _count(org, "org_messages", fallback=lambda: len(org.messages(limit=100000))),
            "decisions_approved": _count_status(org, APPROVED_STATUSES),
            "decisions_rejected": _count_status(org, REJECTED_STATUSES),
        },
    }
    return _clean(snap)


# ---- HTML ----
_STATUS_COLOR = {"green": "#34d399", "amber": "#fbbf24", "red": "#f87171", "unknown": "#5b6478"}
_TYPE_COLOR = {"goal": "#60a5fa", "report": "#34d399", "service_request": "#c084fc", "service_response": "#2dd4bf",
               "decision_memo": "#fbbf24", "alert": "#f87171"}
_SEVERITY_COLOR = {"critical": "#f87171", "high": "#f87171", "medium": "#fbbf24", "warn": "#fbbf24",
                   "warning": "#fbbf24", "low": "#8c96ab", "info": "#8c96ab"}
_GOOD = {"approved", "approved_override", "approve", "go", "executed", "yes", "accept", "accepted"}
_BAD = {"rejected", "reject", "no_go", "no-go", "vetoed", "veto", "veto_reserve", "no", "failed", "blocked"}

_CSS = """body{font:14px system-ui;background:#07090e;color:#e8ecf4;margin:24px}h1{font-size:20px;margin:0 0 12px}
h2{font-size:13px;letter-spacing:.08em;text-transform:uppercase;color:#8c96ab;margin:28px 0 10px}
table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid #1f273a;padding:6px;text-align:left;vertical-align:top}
th{color:#8c96ab;font-weight:600;font-size:12px}.n{text-align:right;white-space:nowrap}.d{color:#8c96ab;font-size:12px}
.strip{display:flex;flex-wrap:wrap;gap:10px;align-items:stretch}.stat{background:#0f141f;border:1px solid #1f273a;border-radius:6px;padding:8px 12px}
.stat b{display:block;font-size:18px}.stat span{color:#8c96ab;font-size:11px;text-transform:uppercase;letter-spacing:.06em}
.badge{display:inline-block;margin:12px 0 0;padding:6px 12px;border-radius:6px;font-weight:700;font-size:12px;letter-spacing:.04em}
.shadow{background:#3a2a05;color:#fbbf24;border:1px solid #fbbf24}.live{background:#3a0d0d;color:#f87171;border:1px solid #f87171}
.rule{background:#0f141f;border-left:3px solid #60a5fa;padding:8px 12px;margin:14px 0 0;font-family:ui-monospace,monospace;font-size:12px}
.top{display:flex;justify-content:center;gap:12px;margin-bottom:12px}.top .card{width:min(520px,100%)}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(270px,1fr));gap:12px}
.card{background:#0f141f;border:1px solid #1f273a;border-radius:8px;padding:12px;overflow-wrap:anywhere}
.card h3{font-size:15px;margin:0 0 2px}.card .who{color:#8c96ab;font-size:11px}.card .m{margin:6px 0 8px;font-style:italic}
.card h4{font-size:11px;color:#8c96ab;text-transform:uppercase;letter-spacing:.06em;margin:10px 0 3px}
.card ul{margin:0;padding-left:16px}.card li{margin:2px 0;font-size:13px}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:6px}
.tag{display:inline-block;padding:1px 7px;border-radius:10px;font-size:11px;font-weight:600;border:1px solid;white-space:nowrap}
.empty{color:#5b6478;font-style:italic;padding:8px 0}code{color:#b8c2d8;font-size:12px}"""


_APPROVE_JS = """<span id=a-out class=d></span><script>
async function approveDecision(id){var k=document.getElementById('g-key'),o=document.getElementById('a-out');
 if(!k||!k.value){o.textContent='Type the board key in the guidance form first.';return;}
 var who=prompt('Approver name');if(!who){return;}
 var r=await fetch('/decisions/'+encodeURIComponent(id)+'/approve',{method:'POST',headers:{'X-Board-Key':k.value,'X-Approver':who}});
 o.textContent=r.ok?'Approved. Reloading...':'Failed ('+r.status+')';if(r.ok){setTimeout(function(){location.reload()},800);}}
</script>"""


def _money(v: Any) -> str:
    try:
        return f"{float(v):,.0f}"
    except (TypeError, ValueError):
        return "0"


def _clock(iso) -> str:
    """ISO UTC timestamp -> 'HH:MM:SS PT' (the event runs on Pacific time)."""
    from datetime import datetime, timedelta, timezone
    try:
        dt = datetime.fromisoformat(str(iso))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone(timedelta(hours=-8))).strftime("%H:%M:%S") + " PT"
    except (TypeError, ValueError):
        return ""


def render_html(snap: dict) -> str:
    e = lambda v: html.escape("" if v is None else str(v), quote=True)  # noqa: E731
    snap = snap or {}
    co, loop, mode = snap.get("company") or {}, snap.get("loop") or {}, snap.get("mode")
    titles = {a.get("agent"): a.get("title") for a in snap.get("org") or []}

    def who(agent: Any) -> str:
        return e(titles.get(agent) or agent or "?")

    def tick(v: Any) -> str:
        return e(_fmt_val(v)) if v is not None else "n/a"

    def stat(label: str, value: str) -> str:
        return f"<div class=stat><span>{e(label)}</span><b>{e(value)}</b></div>"

    def tag(text: Any, color: str) -> str:
        return f"<span class=tag style='color:{color};border-color:{color}'>{e(text)}</span>"

    def tone(*words: Any) -> str:
        """Colour by the first word that is clearly good or bad (status first, then the CFO verdict)."""
        for w in (str(w).lower() for w in words if w):
            if w in _BAD:
                return "#f87171"
            if w in _GOOD:
                return "#34d399"
        return "#fbbf24"

    # header strip
    rank = "n/a" if co.get("rank") is None else f"{_fmt_val(co.get('rank'))}" + (
        f" of {_fmt_val(co.get('teams'))}" if co.get("teams") is not None else "")
    stats = [stat("tick", _fmt_val(co.get("tick"))), stat("ticks left", _fmt_val(co.get("ticks_left"))),
             stat("NEV", fmt_money(co.get("nev"))), stat("rank", rank), stat("cash", fmt_money(co.get("cash"))),
             stat("revenue / tick", fmt_money(co.get("revenue_per_tick"))),
             stat("orbit achieved", _fmt_val(co.get("orbit_achieved")))]
    if loop.get("pulses") is not None:
        stats.append(stat("pulses", _fmt_val(loop.get("pulses"))))
    if _f(loop.get("last_pulse_s_ago")) is not None:
        stats.append(stat("last pulse", f"{_f(loop.get('last_pulse_s_ago')):.0f} s ago"))
    if loop.get("llm_calls") is not None:
        stats.append(stat("LLM calls", _fmt_val(loop.get("llm_calls"))))
    if loop.get("llm_usd") is not None:
        stats.append(stat("LLM spend", fmt_money(loop.get("llm_usd"))))
    if loop.get("started_at"):
        stats.append(stat("loop started", str(loop.get("started_at"))[:19]))
    badge = (f"<div class='badge shadow'>{e(SHADOW_BADGE)}</div>" if mode == "shadow"
             else f"<div class='badge shadow'>HALTED: autonomy stopped itself and waits for a person; nothing is sent to the game</div>"
             if mode == "halted"
             else f"<div class='badge shadow'>APPROVE MODE: approved decisions wait for the board before anything is sent</div>"
             if mode == "approve"
             else f"<div class='badge live'>{e(str(mode or 'unknown').upper())} MODE: approved decisions are sent to the game "
                  "through the ground segment, inside the reserve and the autonomy budget</div>")
    extra = ""
    exec_mode = loop.get("execute_mode")
    if exec_mode:
        extra += f"<div class='badge shadow'>EXECUTION: {e(exec_mode)}</div>"
    cd = loop.get("ceo_directive")
    if isinstance(cd, dict) and cd.get("directive"):
        focus = f" (focus: {who(cd.get('focus_org'))})" if cd.get("focus_org") else ""
        at = f" at tick {tick(cd.get('tick'))}" if cd.get("tick") is not None else ""
        extra += (f"<div class=rule style='border-left-color:#fbbf24;color:#fbbf24'><b>CEO directive:</b> "
                  f"{e(cd.get('directive'))}{focus}{at}</div>")
    llm = loop.get("llm")
    if isinstance(llm, dict):
        ratio = _f(llm.get("cache_hit_ratio"))
        extra += (f"<p class=d>Claude calls: {e(_fmt_val(llm.get('calls') or 0))} · {e(fmt_money(llm.get('usd')))} · "
                  f"cache hit ratio {f'{ratio:.0%}' if ratio is not None else 'n/a'}"
                  f" <span class=d>(in {e(_fmt_val(llm.get('input_tokens')))}, out {e(_fmt_val(llm.get('output_tokens')))}, "
                  f"cache read {e(_fmt_val(llm.get('cache_read_tokens')))}, cache write {e(_fmt_val(llm.get('cache_write_tokens')))} tokens)</span>"
                  + (f" · worker calls {e(_fmt_val(llm.get('worker_calls')))} · worker spend {e(fmt_money(llm.get('worker_usd')))}"
                     if llm.get("worker_calls") is not None else "") + "</p>")
    csum = snap.get("capability_summary") or {}
    cn = snap.get("counts") or {}
    counts = " · ".join(f"{e(_fmt_val(cn.get(k)))} {label}" for k, label in (
        ("goals", "active goals"), ("open_tasks", "open tasks"), ("open_attention", "open attention items"),
        ("messages", "messages"), ("decisions_approved", "decisions approved"),
        ("decisions_rejected", "decisions rejected")) if cn.get(k) is not None)

    # org chart
    def card(a: dict) -> str:
        status = a.get("status") if a.get("status") in _STATUS_COLOR else "unknown"
        boss = a.get("reports_to")
        parts = [f"<div class=card><h3><span class=dot style='background:{_STATUS_COLOR[status]}' title='{e(status)}'></span>"
                 f"{e(a.get('title') or a.get('agent'))}</h3><div class=who>{e(a.get('agent'))} · "
                 f"{'reports to ' + who(boss) if boss else 'top of the org'} · status {e(status)}"
                 f"{' at tick ' + tick(a.get('report_tick')) if a.get('report_tick') is not None else ''}</div>"
                 f"<div class=m>{e(a.get('mission'))}</div>"]
        kpis = a.get("kpis") or {}
        parts.append("<h4>KPIs</h4>")
        if kpis:
            parts.append("<ul>" + "".join(f"<li>{e(k)}: <b>{e(_fmt_val(v))}</b></li>" for k, v in kpis.items()) + "</ul>")
        else:
            parts.append("<div class=empty>no report yet</div>")
        if a.get("kpi_names"):
            parts.append(f"<div class=d>charter KPIs: {e(', '.join(map(str, a['kpi_names'])))}</div>")
        if a.get("top_risk"):
            parts.append(f"<div class=d>top risk: {e(a['top_risk'])}</div>")
        parts.append("<h4>Goals</h4>")
        if a.get("goals"):
            items = []
            for g in a["goals"]:
                bits = [f"{e(g.get('kpi'))} target {e(_fmt_val(g.get('target')))}" if g.get("target") is not None else e(g.get("kpi"))]
                if g.get("deadline_tick") is not None:
                    bits.append(f"by tick {tick(g.get('deadline_tick'))}")
                if g.get("budget_usd") is not None:
                    bits.append(f"budget {e(fmt_money(g.get('budget_usd')))}")
                if g.get("set_by"):
                    bits.append(f"set by {who(g.get('set_by'))}")
                items.append(f"<li>{e(g.get('objective'))}<div class=d>{' · '.join(bits)}</div></li>")
            parts.append("<ul>" + "".join(items) + "</ul>")
        else:
            parts.append("<div class=empty>no active goals</div>")
        parts.append("<h4>Open attention</h4>")
        if a.get("open_attention"):
            parts.append("<ul>" + "".join(
                f"<li>{tag(x.get('severity'), _SEVERITY_COLOR.get(str(x.get('severity')).lower(), '#fbbf24'))} "
                f"{e(x.get('kind'))}: {e(x.get('summary'))} <span class=d>tick {tick(x.get('tick'))}</span></li>"
                for x in a["open_attention"]) + "</ul>")
        else:
            parts.append("<div class=empty>nothing needs attention</div>")
        parts.append("<h4>Open tasks</h4>")
        if a.get("open_tasks"):
            parts.append("<ul>" + "".join(
                f"<li>{e(t.get('title'))}<div class=d>{e(t.get('assignee'))} · {e(t.get('status'))}"
                f"{' · due tick ' + tick(t.get('due_tick')) if t.get('due_tick') is not None else ''}</div></li>"
                for t in a["open_tasks"]) + "</ul>")
        else:
            parts.append("<div class=empty>no open tasks</div>")
        cs = csum.get(a.get("agent"))
        if cs:
            parts.append(f"<div class=d style='margin-top:8px'>can do: {e(cs.get('built'))} built · "
                         f"{e(cs.get('partial'))} partial · {e(cs.get('missing'))} missing</div>")
        if a.get("decides_alone"):
            parts.append(f"<div class=d style='margin-top:8px'>decides alone: {e(', '.join(map(str, a['decides_alone'])))}</div>")
        return "".join(parts) + "</div>"

    agents = snap.get("org") or []
    top = "".join(card(a) for a in agents if not a.get("reports_to"))
    rest = "".join(card(a) for a in agents if a.get("reports_to"))
    chart = (f"<div class=top>{top}</div><div class=grid>{rest}</div>" if agents
             else "<div class=empty>no org charters loaded</div>")

    # decisions
    drows = []
    for d in snap.get("decisions") or []:
        memo = d.get("memo") or {}
        p = _f(memo.get("p_success"))
        verdict = memo.get("verdict")
        label = " / ".join(str(x) for x in (verdict, d.get("status")) if x) or "n/a"
        votes = d.get("votes") or {}
        vote_txt = ", ".join(f"{who(k)}: {e(_fmt_val(v))}" for k, v in votes.items()) or "no votes"
        appr = ", ".join(who(x) for x in d.get("approvers") or []) or "none"
        override = " <span class=d>(CEO override)</span>" if memo.get("ceo_override") else ""
        boost = (f"<div class=d>measured {e(fmt_money(memo.get('base_delta_nev')))} + owner incentive {e(fmt_money(memo.get('incentive_usd')))}</div>"
                 if memo.get("incentive_usd") else "")
        drows.append(
            f"<tr><td class=n>{e(_clock(d.get('at')))}</td><td class=n>{tick(d.get('tick'))}</td><td>{who(d.get('proposer'))}</td>"
            f"<td>{e(d.get('title'))}<div class=d>{e(d.get('kind'))} · {e(_fmt_val(d.get('n_actions') or 0))} drafted actions</div></td>"
            f"<td class=n>{e(fmt_money(d.get('cost_usd')))}</td><td class=n>{e(fmt_money(d.get('delta_nev')))}{boost}</td>"
            f"<td class=n>{e(f'{p:.0%}') if p is not None else 'n/a'}</td>"
            f"<td>{tag(label, tone(d.get('status'), verdict))}{override}</td>"
            f"<td>{appr}<div class=d>{vote_txt}</div></td></tr>")
    decisions = ("<table><tr><th class=n>time</th><th class=n>tick</th><th>proposer</th><th>title</th><th class=n>cost</th>"
                 "<th class=n>ΔNEV</th><th class=n>P(success)</th><th>verdict / status</th><th>approvers and votes</th></tr>"
                 + "".join(drows) + "</table>") if drows else "<div class=empty>no decisions yet</div>"

    # execution queue
    erows = []
    for x in loop.get("executions") or []:
        st = x.get("status")
        btn = ""
        if st == "awaiting_board":
            btn = (f" <button data-decision=\"{e(x.get('decision_id'))}\" onclick=\"approveDecision(this.dataset.decision)\">Approve</button>")
        erows.append(f"<tr><td>{e(x.get('execution_id'))}</td><td>{tag(st, tone(st))}{btn}</td>"
                     f"<td>{e(x.get('detail'))}</td><td class=n>{tick(x.get('tick'))}</td></tr>")
    exec_html = ("<table><tr><th>execution</th><th>status</th><th>detail</th><th class=n>tick</th></tr>"
                 + "".join(erows) + "</table>") if erows else "<div class=empty>no executions yet</div>"
    if any(x.get("status") == "awaiting_board" for x in loop.get("executions") or []):
        exec_html += _APPROVE_JS

    # feed
    frows = [f"<tr><td class=n>{tick(m.get('tick'))}</td>"
             f"<td>{tag(m.get('type'), _TYPE_COLOR.get(str(m.get('type')), '#8c96ab'))}</td>"
             f"<td style='white-space:nowrap'>{who(m.get('sender'))} → {who(m.get('recipient'))}</td>"
             f"<td>{e(m.get('summary'))}</td></tr>" for m in snap.get("feed") or []]
    feed = ("<table><tr><th class=n>tick</th><th>type</th><th>from → to</th><th>summary</th></tr>"
            + "".join(frows) + "</table>") if frows else "<div class=empty>no messages yet</div>"

    # need-to-know
    arows = [f"<tr><td style='white-space:nowrap'>{who(agent)}</td><td>"
             + (" ".join(f"<code>{e(r)}</code>" for r in reads or []) or "<span class=empty>nothing</span>")
             + "</td></tr>" for agent, reads in (snap.get("access_matrix") or {}).items()]
    access = ("<table><tr><th>agent</th><th>may read (scoped views only)</th></tr>" + "".join(arows) + "</table>"
              ) if arows else "<div class=empty>no access matrix</div>"
    rules = " · ".join(e(str(r).replace("_", " ")) for r in snap.get("sharing_rules") or [])

    # capabilities
    cap_color = {"built": "#34d399", "partial": "#fbbf24", "missing": "#f87171"}
    crows = []
    for agent, rows in (snap.get("capabilities") or {}).items():
        for c in rows or []:
            iss = c.get("issue")
            crows.append(f"<tr><td style='white-space:nowrap'>{who(agent)}</td><td>{e(c.get('capability'))}</td>"
                         f"<td>{tag(c.get('status'), cap_color.get(str(c.get('status')), '#8c96ab'))}</td>"
                         f"<td>{e(c.get('evidence'))}</td><td>{'#' + e(iss) if iss else ''}</td></tr>")
    caps_html = ("<table><tr><th>org</th><th>capability</th><th>status</th><th>evidence</th><th>issue</th></tr>"
                 + "".join(crows) + "</table>") if crows else "<div class=empty>no capability map</div>"
    brows = [f"<li>{e(b.get('title'))}<div class=d>{e(b.get('status'))}"
             f"{' · due tick ' + tick(b.get('due_tick')) if b.get('due_tick') is not None else ''}"
             f"{' · ' + e(b.get('reason')) if b.get('reason') else ''}</div></li>" for b in snap.get("build_backlog") or []]
    backlog_html = "<ul>" + "".join(brows) + "</ul>" if brows else "<div class=empty>no build requests yet</div>"

    loop_d = snap.get("loop") or {}
    memos = "".join(f"<li><b>to {e(str(g.get('recipient')))}</b> · tick {e(str(g.get('tick')))} · {e(str(g.get('author') or 'board'))}"
                    f"<div class=d>{e(str(g.get('text') or '')[:600])}</div></li>" for g in loop_d.get("guidance") or [])
    drv = loop_d.get("launch_driver") or {}
    drv_hist = "".join(f"<li class=d>tick {e(str(h.get('tick')))}: {e(str(h.get('what')))}</li>" for h in (drv.get("history") or [])[-6:][::-1])
    driver_html = (f"<h2>Launch driver</h2><p><b>{e(str(drv.get('status') or 'idle'))}</b>: {e(str(drv.get('detail') or ''))}"
                   f"{' · mission ' + e(str(drv.get('mission_id'))) if drv.get('mission_id') else ''}</p><ul>{drv_hist}</ul>") if drv else ""
    rule_rows = "".join(
        f"<tr><td>{'<b style=\"color:#f87171\">BLOCKING</b>' if r.get('blocking') and not r.get('waived') else ('waived by ' + e(str(r.get('waived_by') or '')) if r.get('waived') else 'advisory')}</td>"
        f"<td><b>{e(str(r.get('title')))}</b><div class=d>{e(str(r.get('text')))}</div></td>"
        f"<td class=d>{e(', '.join(r.get('applies_to') or []))}</td><td class=d>{e(json.dumps(r.get('evidence'))[:260])}</td></tr>"
        for r in loop_d.get("rules") or [])
    strat = loop_d.get("strategist") or {}
    rules_html = (f"<h2>Company rules (written by the strategist from past failures)</h2><p class=d>{e(str(strat.get('summary') or ''))}</p>"
                  f"<table><tr><th>status</th><th>rule</th><th>applies to</th><th>evidence</th></tr>{rule_rows}</table>") if rule_rows else ""
    workers_html = ""
    if "workers" in loop_d:
        wc = loop_d.get("worker_counts") or {}
        wrows = "".join(
            f"<tr><td>{tick(w.get('spawned_tick'))}</td><td>{who(w.get('vp'))}</td><td>{e(w.get('role'))}</td>"
            f"<td>{e(str(w.get('task') or '')[:300])}</td><td>{e(w.get('status'))}</td>"
            f"<td>{e(str(w.get('result') or '')[:300])}</td><td>{e(str(w.get('next_step') or '')[:300])}</td>"
            f"<td>{e(fmt_money(w.get('cost_usd')))}</td></tr>" for w in loop_d.get("workers") or [])
        workers_html = (f"<h2>Subagents spun up by VPs</h2><p class=d>{e(_fmt_val(wc.get('running') or 0))} running / "
                        f"{e(_fmt_val(wc.get('closed') or 0))} closed / {e(_fmt_val(wc.get('failed') or 0))} failed</p>"
                        f"<table><tr><th>tick</th><th>VP</th><th>role</th><th>task</th><th>status</th><th>result</th>"
                        f"<th>next step</th><th>cost</th></tr>{wrows}</table>")
    guidance_html = f"<h2>Board guidance</h2><ul>{memos or '<li class=d>no active guidance</li>'}</ul>"
    if loop_d.get("guidance_form"):
        from .guidance import FORM_HTML
        guidance_html += FORM_HTML
    autonomy_html = ""
    au = loop_d.get("autonomy")
    if isinstance(au, dict):
        if au.get("halted"):
            a_txt, a_col = f"HALTED: {au.get('halted')}", "#ef4444"
        elif au.get("enabled"):
            a_txt, a_col = "ON", "#22c55e"
        else:
            a_txt, a_col = "OFF", "#9ca3af"
        a_head = a_txt if a_txt.startswith("HALTED") else f"AUTONOMOUS SHIPPING: {a_txt}"
        a_who = f" · switched by {e(au.get('by'))} at {e(au.get('at'))}" if au.get("by") or au.get("at") else ""
        autonomy_html = (f"<section id=autonomy-panel style=\"border:2px solid {a_col};padding:8px 12px;margin:8px 0\">"
                         f"<b style=\"color:{a_col}\">{e(a_head)}</b> "
                         f"<span class=d>budget ${_money(au.get('spent_usd'))} of ${_money(au.get('budget_usd'))} used{a_who}"
                         f" · owner launch incentive ${_money(au.get('launch_incentive_usd'))}</span>")
        if loop_d.get("guidance_form"):
            autonomy_html += (" <button onclick=\"setAutonomy(true)\">Turn ON</button> <button onclick=\"setAutonomy(false)\">Turn OFF</button>"
                              " <button onclick=\"setIncentive()\">Set launch incentive</button>"
                              " <span id=au-out class=d></span><script>"
                              "async function setAutonomy(on){var k=document.getElementById('g-key'),o=document.getElementById('au-out');"
                              "var key=k?k.value:'';if(!key){key=prompt('Board key')||'';}if(!key){return;}"
                              "var by=prompt('Your name')||'board';"
                              "var r=await fetch('/autonomy',{method:'POST',headers:{'Content-Type':'application/json','X-Board-Key':key},"
                              "body:JSON.stringify({enabled:on,by:by})});"
                              "if(r.ok){location.reload();}else{o.textContent='Failed ('+r.status+')';}}"
                              "async function setIncentive(){var k=document.getElementById('g-key'),o=document.getElementById('au-out');"
                              "var key=k?k.value:'';if(!key){key=prompt('Board key')||'';}if(!key){return;}"
                              "var v=prompt('Owner launch incentive in dollars (0 turns it off)');if(v===null||v===''||isNaN(Number(v))){return;}"
                              "var r=await fetch('/autonomy/incentive',{method:'POST',headers:{'Content-Type':'application/json','X-Board-Key':key},"
                              "body:JSON.stringify({usd:Number(v),by:'board'})});"
                              "if(r.ok){location.reload();}else{o.textContent='Failed ('+r.status+')';}}"
                              "</script>")
        autonomy_html += "</section>"
    tabs = [("overview", "Overview"), ("structure", "Company structure"), ("decisions", "Decisions"), ("rules", "Rules"),
            ("feed", "Live feed"), ("subagents", "Subagents"), ("capabilities", "Capabilities")]
    nav = "".join(f"<a class=tab href='#{k}' data-tab='{k}'>{e(label)}</a>" for k, label in tabs)
    return f"""<!doctype html><html><head><meta charset=utf-8>
<title>ButtonsMissing Org: autonomous company portal</title><style>{_CSS}
.tabs{{display:flex;flex-wrap:wrap;gap:6px;margin:14px 0 10px;border-bottom:1px solid #1f273a;padding-bottom:8px}}
.tab{{padding:6px 14px;border-radius:8px;border:1px solid #1f273a;color:#8c96ab;text-decoration:none;font-weight:600}}
.tab.on{{background:#1b2540;color:#e8ecf4;border-color:#60a5fa}}.panel{{display:none}}.panel.on{{display:block}}</style></head><body>
<h1>ButtonsMissing Org: autonomous company portal</h1>
<div class=strip>{''.join(stats)}</div>
{autonomy_html}{badge}
<p class=d>{counts} · refreshes every 5 s, pauses while you type · <a href="/org.json" style="color:#60a5fa">JSON</a></p>
<nav class=tabs>{nav}</nav>
<section class=panel id=p-overview>{extra}<div class=rule>{e(DELTA_NEV_RULE)}</div>
{driver_html}
{guidance_html}</section>
<section class=panel id=p-structure><h2>Org chart</h2>{chart}
<h2>Need-to-know</h2>{access}
<p class=d>{rules}</p></section>
<section class=panel id=p-decisions><h2>Decisions</h2>{decisions}
<h2>Execution queue</h2>{exec_html}</section>
<section class=panel id=p-rules>{rules_html or "<h2>Company rules</h2><div class=empty>no rules yet</div>"}</section>
<section class=panel id=p-feed><h2>Live feed</h2>{feed}</section>
<section class=panel id=p-subagents>{workers_html or "<h2>Subagents spun up by VPs</h2><div class=empty>no subagents yet</div>"}</section>
<section class=panel id=p-capabilities><h2>Capabilities: what each org can do today</h2>{caps_html}
<h2>Platform build backlog (VP Infra &amp; Platform Engineering)</h2>{backlog_html}</section>
<script>
function showTab(){{var t=(location.hash||'#overview').slice(1);if(!document.getElementById('p-'+t))t='overview';
 document.querySelectorAll('.panel').forEach(function(p){{p.classList.toggle('on',p.id==='p-'+t)}});
 document.querySelectorAll('.tab').forEach(function(a){{a.classList.toggle('on',a.dataset.tab===t)}});}}
window.addEventListener('hashchange',showTab);showTab();
(function(){{var k=document.getElementById('g-key');
 if(k){{try{{k.value=sessionStorage.getItem('bm-board-key')||'';}}catch(x){{}}
  k.addEventListener('input',function(){{try{{sessionStorage.setItem('bm-board-key',k.value);}}catch(x){{}}}});}}
 function busy(){{var a=document.activeElement,t=document.getElementById('g-text');
  return !!((a&&/^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName))||(t&&t.value));}}
 setInterval(function(){{if(!busy())location.reload();}},5000);}})();
</script>
</body></html>"""


# ---- app ----
def create_app(get_snapshot):
    """Read-only FastAPI app. `get_snapshot()` returns the dict produced by `snapshot()`."""
    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse, JSONResponse

    app = FastAPI(title="ButtonsMissing Org portal", docs_url=None, redoc_url=None, openapi_url=None)
    no_store = {"Cache-Control": "no-store"}

    @app.get("/", response_class=HTMLResponse)
    def index():
        try:
            page = render_html(get_snapshot())
        except Exception as exc:  # keep the page refreshing through a transient store error; never echo details
            page = ('<!doctype html><html><head><meta charset=utf-8><meta http-equiv="refresh" content="5">'
                    "<title>ButtonsMissing Org: autonomous company portal</title></head>"
                    "<body style='font:14px system-ui;background:#07090e;color:#e8ecf4;margin:24px'>"
                    f"<h1>Org snapshot unavailable ({html.escape(type(exc).__name__)})</h1><p>Retrying in 5 s.</p></body></html>")
            return HTMLResponse(page, status_code=503, headers=no_store)
        return HTMLResponse(page, headers=no_store)

    @app.get("/org.json")
    def org_json():
        return JSONResponse(get_snapshot(), headers=no_store)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app
