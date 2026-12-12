"""Board guidance: the human owner writes memos (short notes or essays) that steer the company.

A memo goes to the CEO, to one VP, or to "all". It is the only inbound channel from a person, it is
authenticated with ORG_BOARD_KEY, and it is trusted operator direction (unlike other teams' text).
Need-to-know: a VP sees memos addressed to it or to "all"; the CEO sees every memo.
Effects: the memo is shown on the recipient's card, becomes a task for that org, and is included in the
recipient's context for Claude reviews.
"""

from __future__ import annotations

import hmac
import os
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import Header, HTTPException
from pydantic import BaseModel, Field

from . import charters

MAX_TEXT = 4000
DDL = """CREATE TABLE IF NOT EXISTS org_guidance (guidance_id TEXT PRIMARY KEY, recipient TEXT NOT NULL, author TEXT NOT NULL,
    text TEXT NOT NULL, tick INTEGER NOT NULL, expires_tick INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'active', created_at TEXT)"""


class Memo(BaseModel):
    to: str = Field(default="ceo", description="ceo, a VP id, or 'all'")
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    author: str = Field(default="board", max_length=40)
    ttl_ticks: int = Field(default=1500, ge=1, le=10080)


def init(org) -> None:
    org.db._execute(DDL)


def post(org, to: str, text: str, tick: int, author: str = "board", ttl_ticks: int = 1500) -> str:
    if to != "all" and to not in charters.agents():
        raise ValueError(f"unknown recipient {to!r}")
    text = text.strip()
    if not text or len(text) > MAX_TEXT:
        raise ValueError("memo must be 1..4000 characters")
    gid = f"gd-{uuid.uuid4().hex[:10]}"
    org.db._execute("INSERT INTO org_guidance (guidance_id, recipient, author, text, tick, expires_tick, status, created_at) "
                    "VALUES (?,?,?,?,?,?,'active',?)",
                    (gid, to, author[:40], text, tick, tick + ttl_ticks, datetime.now(timezone.utc).isoformat()))
    targets = [a for a in charters.agents() if a != "ceo"] if to == "all" else [to]
    for agent in targets:   # one task per addressed org so the memo is tracked to completion
        org.add_task(agent, "lead", f"Board guidance: {text[:110]}", tick, due_tick=tick + min(ttl_ticks, 600),
                     detail={"guidance_id": gid}, task_id=f"guidance:{gid}:{agent}")
    return gid


def active(org, tick: int, agent: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
    """Memos visible to `agent` (None = operator view, everything)."""
    rows = org.db._fetchall("SELECT * FROM org_guidance WHERE status='active' AND expires_tick>? ORDER BY tick DESC, created_at DESC LIMIT ?",
                            (tick, limit))
    if agent is None or agent == "ceo":
        return rows
    return [r for r in rows if r["recipient"] in (agent, "all")]


def retire(org, guidance_id: str) -> None:
    org.db._execute("UPDATE org_guidance SET status='retired' WHERE guidance_id=?", (guidance_id,))
    org.db._execute("UPDATE org_tasks SET status='done' WHERE status='open' AND task_id LIKE ?", (f"guidance:{guidance_id}:%",))


def for_context(org, tick: int, agent: str, max_chars: int = 2000) -> list[str]:
    """Memo texts for an agent's Claude context, newest first, bounded."""
    out, used = [], 0
    for r in active(org, tick, agent):
        t = r["text"][: max_chars - used]
        if not t:
            break
        out.append(t)
        used += len(t)
    return out


def routes(app, org, tick_fn, key: str | None = None) -> None:
    key = key if key is not None else os.getenv("ORG_BOARD_KEY", "")

    def board(x_board_key: str = Header("")) -> None:
        if not key or not hmac.compare_digest(x_board_key, key):
            raise HTTPException(status_code=403, detail="board key required")

    @app.post("/guidance")
    def post_memo(memo: Memo, x_board_key: str = Header("")) -> dict[str, Any]:
        board(x_board_key)
        try:
            gid = post(org, memo.to, memo.text, int(tick_fn() or 0), memo.author, memo.ttl_ticks)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "guidance_id": gid, "to": memo.to}

    @app.post("/guidance/{guidance_id}/retire")
    def retire_memo(guidance_id: str, x_board_key: str = Header("")) -> dict[str, Any]:
        board(x_board_key)
        retire(org, guidance_id)
        return {"ok": True}


FORM_HTML = """<section id=guidance-form><h2>Send guidance to the company</h2>
<p class=d>Write a short note or a longer memo. It goes to the CEO, one VP, or everyone, becomes a tracked task and is read in the next review.</p>
<select id=g-to><option value=ceo>CEO</option><option value=all>Everyone</option><option value=vp_launch>VP Launch &amp; Flight</option>
<option value=vp_orbital>VP Orbital Assets</option><option value=vp_markets>VP Markets &amp; Sales</option><option value=cfo>CFO</option>
<option value=vp_infra>VP Infra &amp; Platform Engineering</option><option value=vp_ventures>VP New Ventures</option></select>
<input id=g-key type=password placeholder="board key" autocomplete=off>
<br><textarea id=g-text rows=5 style="width:100%;max-width:900px" maxlength=4000 placeholder="Your guidance..."></textarea><br>
<button onclick="sendGuidance()">Send</button> <span id=g-out class=d></span>
<script>
async function sendGuidance(){var o=document.getElementById('g-out'),t=document.getElementById('g-text'),k=document.getElementById('g-key');
 if(!k.value){o.textContent='Type the board key first.';k.focus();return;}
 if(!t.value.trim()){o.textContent='Write the guidance first.';t.focus();return;}
 o.textContent='Sending...';
 try{var r=await fetch('/guidance',{method:'POST',headers:{'Content-Type':'application/json','X-Board-Key':k.value},
  body:JSON.stringify({to:document.getElementById('g-to').value,text:t.value.trim()})});
  if(r.ok){t.value='';o.textContent='Sent. It is read in the next review.';setTimeout(function(){location.reload()},1200);}
  else{o.textContent=r.status==403?'Board key is wrong.':r.status==422?'Text is empty or longer than 4000 characters.':'Failed ('+r.status+')';}
 }catch(err){o.textContent='Could not reach the portal. Try again.';}}
</script></section>"""
