"""Local economics dashboard. Reads only files in data/; makes zero game API calls.

    python3 -m economy.dashboard        (from economy-ryan/)  ->  http://127.0.0.1:8050

Needs `python3 -m economy.recorder` running to have anything to show.
"""
import bisect
import json
import sys
import threading
import time
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .horizon import ticks_left

DATA = Path(__file__).resolve().parent.parent / "data"
BASELINE = 4_000_000
# NEV terms from /docs/physics section 6, mapped to the fields we record.
NEV_TERMS = [
    ("Liquid Cash", "leaderboard score.cash, whoami.cash_usd, telemetry_pulse.cash", "measured"),
    ("Escrowed Cash", "leaderboard score.escrowed_cash", "measured"),
    ("Appraised Active Off-Earth Infrastructure (1.10x active, 0.05x wrecks)", "leaderboard score.infrastructure_value", "measured, mapping inferred from the name"),
    ("Active Fleets, Stowed Kits", "leaderboard score.fleet_value", "measured, mapping inferred from the name"),
    ("Recovered Boosters, Secondary Earth Pads", "leaderboard score.earth_pads_and_boosters_value", "measured"),
    ("Conservative Hub Stockpiles", "leaderboard score.inventory_value + depot_inventory_value", "measured, mapping inferred from the name"),
    ("Credit Debt (subtracted)", "leaderboard score.credit_debt, telemetry_pulse.credit_debt", "measured"),
    ("Penalties (not in the published formula)", "leaderboard score.penalties", "measured; whether NEV subtracts it is unconfirmed"),
]
# leaderboard score field -> chart label, sign. Other = NEV minus these, so a wrong mapping shows up as a non-zero Other.
BOARD_PARTS = [("cash", "Cash", 1), ("escrowed_cash", "Escrowed cash", 1), ("fleet_value", "Fleet", 1),
               ("infrastructure_value", "Off-Earth infrastructure", 1), ("inventory_value", "Stockpiles", 1),
               ("depot_inventory_value", "Depot stock", 1), ("earth_pads_and_boosters_value", "Earth pads and boosters", 1),
               ("credit_debt", "Debt (negative)", -1)]
KNOWN_WHOAMI = {"cash_usd", "net_economic_value", "physical_off_earth_assets_value"}


def decisions() -> dict:
    """Current verdicts from economy.decision (local files only). Never lets a failure break the page."""
    try:
        from . import decision
        return {"rows": decision.verdicts()}
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


class Tail:
    """Reads only the lines appended since the last call."""

    def __init__(self, path: Path):
        self.path, self.offset = path, 0

    def read(self) -> list[dict]:
        if not self.path.exists():
            return []
        with self.path.open("rb") as f:
            f.seek(self.offset)
            chunk = f.read()
        end = chunk.rfind(b"\n") + 1  # ignore a half-written last line
        self.offset += end
        out = []
        for line in chunk[:end].splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
        return out


class State:
    def __init__(self, data: Path = DATA):
        self.data = data
        self.stream, self.who, self.gapfile = Tail(data / "stream.jsonl"), Tail(data / "whoami.jsonl"), Tail(data / "gaps.jsonl")
        self.boardfile, self.board, self.boards = Tail(data / "leaderboard.jsonl"), None, []
        self.pulses, self.receipts, self.fills, self.feed, self.whoamis, self.gaps = [], [], [], [], [], []
        self.kinds = Counter()
        self.seqs = defaultdict(lambda: [None, None, 0])  # epoch -> [min_seq, max_seq, count]
        self.last_recv = None
        self.weather, self.home_id = {}, None
        self.lock = threading.Lock()

    def update(self):
        for row in self.stream.read():
            p = row.get("packet") or {}
            kind, d, seq = p.get("kind"), p.get("data") or {}, p.get("seq")
            self.kinds[kind] += 1
            self.last_recv = row.get("recv_ts")
            if seq is not None:
                s = self.seqs[row.get("stream_epoch")]
                s[0] = seq if s[0] is None else min(s[0], seq)
                s[1] = seq if s[1] is None else max(s[1], seq)
                s[2] += 1
            if kind == "telemetry_pulse":
                self.pulses.append({"tick": p.get("tick"), "epoch": row.get("stream_epoch"), "cash": d.get("cash"), "debt": d.get("credit_debt") or 0,
                                    "rev": (d.get("beamed_power_revenue_usd") or 0) + (d.get("orbital_compute_revenue_usd") or 0)})
                self.weather = d.get("home_weather") or self.weather
                self.home_id = d.get("home_spaceport_id") or self.home_id
            elif kind == "action_receipt":
                self.receipts.append({"seq": seq, "tick": p.get("tick"), "ok": d.get("ok"), "summary": d.get("summary")})
            elif kind == "order_fill":
                self.fills.append(d)
            elif kind in ("event", "dm_received"):
                self.feed.append({"tick": p.get("tick"), "kind": kind, **d})
        for row in self.who.read():
            w = row.get("whoami") or {}
            # INFERRED: any other numeric whoami field named *_value is a further NEV component
            extra = {k: v for k, v in w.items() if k.endswith("_value") and k not in KNOWN_WHOAMI and isinstance(v, (int, float))}
            self.whoamis.append({"recv_ts": row.get("recv_ts"), "tick": w.get("tick"), "cash": w.get("cash_usd"),
                                 "nev": w.get("net_economic_value"), "home": w.get("home_spaceport_id"),
                                 "off_earth": w.get("physical_off_earth_assets_value") or 0, "extra": extra})
        self.gaps += self.gapfile.read()
        for row in self.boardfile.read():
            self.board = row
            if (row.get("row") or {}).get("score"):
                self.boards.append(row)

    def nev_parts(self) -> dict:
        """NEV split into the parts we can measure; Other = NEV minus those parts."""
        out = {"ticks": [], "nev": [], "parts": defaultdict(list)}
        if self.boards:  # the leaderboard's own score breakdown (every 60 s) beats guessing from whoami
            for b in self.boards:
                sc = b["row"]["score"]
                known = 0
                for field, label, sign in BOARD_PARTS:
                    v = sign * (sc.get(field) or 0)
                    out["parts"][label].append(v); known += v
                out["parts"]["Other (NEV minus known parts)"].append(sc.get("net_economic_value", 0) - known)
                out["ticks"].append(b.get("tick")); out["nev"].append(sc.get("net_economic_value"))
            out["source"] = "leaderboard score, every 60 s"
            return out
        out["source"] = "whoami only (no leaderboard row yet)"
        ticks = [p["tick"] for p in self.pulses]
        for w in self.whoamis:
            if w["nev"] is None or w["cash"] is None or w["tick"] is None:
                continue
            i = bisect.bisect_right(ticks, w["tick"]) - 1      # latest pulse at or before this reading
            debt = self.pulses[i]["debt"] if i >= 0 else 0
            out["ticks"].append(w["tick"]); out["nev"].append(w["nev"])
            out["parts"]["Cash"].append(w["cash"])
            out["parts"]["Off-Earth assets"].append(w["off_earth"])
            for k, v in w["extra"].items():
                out["parts"][k].append(v)
            out["parts"]["Other (NEV minus known parts)"].append(w["nev"] - w["cash"] - w["off_earth"] - sum(w["extra"].values()) + debt)
            out["parts"]["Debt (negative)"].append(-debt)
        n = len(out["ticks"])
        out["parts"] = {k: v for k, v in out["parts"].items() if len(v) == n}  # drop fields that appeared mid-match
        return out

    def impact(self, ledger: list[dict]) -> list[dict]:
        """NEV just before and first reading after each spend. An estimate: other things move NEV between readings."""
        readings = [w for w in self.whoamis if w["nev"] is not None and w["tick"] is not None]
        rows = []
        for r in ledger:
            if not r.get("receipts"):
                continue
            before = next((w for w in reversed(readings) if w["tick"] <= r["prev_tick"]), None)
            after = next((w for w in readings if w["tick"] >= r["tick"]), None)
            d = None if not (before and after) else after["nev"] - before["nev"]
            verdict = "too soon to tell" if d is None else "raised score" if d > 0.5 else "lowered score" if d < -0.5 else "no change"
            rows.append({"tick": r["tick"], "action": r["action"], "cash_change": r["amount"], "nev_change": d, "verdict": verdict,
                         "window": None if d is None else [before["tick"], after["tick"]]})
        return rows

    def ledger(self) -> list[dict]:
        """One row per tick where cash moved. Receipts carry no dollar amount, so the
        amount is the cash change between pulses and receipts are matched by tick."""
        # Arrival order, not tick order: when the server rewinds, the same ticks arrive twice with different cash, and
        # sorting by tick would read the rewind as money appearing from nowhere.
        pulses = [p for p in self.pulses if p["cash"] is not None and p["tick"] is not None]
        rows, total, used = [], 0.0, set()
        if pulses and abs(pulses[0]["cash"] - BASELINE) > 0.005:
            total = pulses[0]["cash"] - BASELINE
            rows.append({"tick": pulses[0]["tick"], "amount": total, "total": total, "flag": True,
                         "action": "Change from the $4M baseline before recording started"})
        for prev, cur in zip(pulses, pulses[1:]):
            amount = cur["cash"] - prev["cash"]
            if abs(amount) < 0.005:
                continue
            if cur["epoch"] != prev["epoch"] and cur["tick"] <= prev["tick"]:
                total += amount
                rows.append({"tick": cur["tick"], "prev_tick": prev["tick"], "receipts": 0, "amount": amount, "total": total, "flag": True,
                             "action": f"SERVER REWIND: the match went back from tick {prev['tick']} to tick {cur['tick']}; "
                                       f"cash moves in between were undone ({'+' if amount >= 0 else '-'}${abs(amount):,.0f} net). Not income or spending."})
                continue
            acts = [r for r in self.receipts if r["ok"] and r["seq"] not in used and prev["tick"] <= (r["tick"] or -1) <= cur["tick"]]
            used.update(r["seq"] for r in acts)
            d_rev, d_debt = cur["rev"] - prev["rev"], cur["debt"] - prev["debt"]
            notes = [r["summary"] or "(no summary)" for r in acts]
            if d_rev > 0:
                notes.append(f"revenue +${d_rev:,.0f}")
            if abs(d_debt) > 0.005:
                notes.append(f"credit {'draw' if d_debt > 0 else 'repayment'} ${abs(d_debt):,.0f}")
            unexplained = not acts and abs(amount - d_rev - d_debt) > 1 + 0.025 * abs(d_debt)
            total += amount
            if not acts and not unexplained:
                continue  # plain revenue or credit ticks stay out of the ledger; the total still includes them
            if unexplained and notes:
                notes.insert(0, "UNEXPLAINED beyond")
            rows.append({"tick": cur["tick"], "prev_tick": prev["tick"], "receipts": len(acts),
                         "amount": amount, "total": total, "flag": unexplained,
                         "action": " ".join(notes[:2]) + "".join("; " + n for n in notes[2:]) if unexplained and notes else "; ".join(notes) or "UNEXPLAINED: no receipt, revenue or credit change this tick"})
        return rows

    def spaceport(self) -> dict:
        home = self.home_id or (self.whoamis[-1]["home"] if self.whoamis else None)
        card = {"id": home, "weather": self.weather}
        try:
            cat = json.loads((self.data / "catalog.json").read_text())
            sp = next((s for s in cat.get("earth_spaceports", []) if s.get("id") == home), {})
            card.update({k: sp.get(k) for k in ("name", "region", "propellant_cost_mult", "manufacturing_cost_mult",
                                                "min_azimuth_deg", "max_azimuth_deg")})
        except (OSError, ValueError):
            card["note"] = "catalog.json not recorded yet"
        return card

    def snapshot(self) -> dict:
        with self.lock:  # one reader at a time; browser tabs share this state
            return self._snapshot()

    def _snapshot(self) -> dict:
        self.update()
        last_p = self.pulses[-1] if self.pulses else {}
        last_w = self.whoamis[-1] if self.whoamis else {}
        cash = last_p.get("cash", last_w.get("cash"))
        step = max(1, len(self.pulses) // 600)  # keep the chart payload small
        prices = defaultdict(list)
        for f in self.fills:
            prices[f.get("commodity")].append([f.get("tick"), f.get("price")])
        missing = sum((s[1] - s[0] + 1) - s[2] for s in self.seqs.values() if s[0] is not None)
        ledger = self.ledger()
        return {
            "nev_parts": self.nev_parts(), "impact": self.impact(ledger)[::-1][:200], "terms": NEV_TERMS, "board": self.board, "decisions": decisions(),
            "headline": {"cash": cash, "debt": last_p.get("debt"), "nev": last_w.get("nev"),
                         "tick": last_p.get("tick", last_w.get("tick")),
                         # end-game = last 600 ticks (astrokit.economy.ENDGAME_TICKS): no new bids, no stockpile dumps, repay debt
                         "ticks_left": None if last_p.get("tick", last_w.get("tick")) is None else ticks_left(last_p.get("tick", last_w.get("tick"))),
                         "cash_change": None if cash is None else cash - BASELINE,
                         "nev_change": None if last_w.get("nev") is None else last_w["nev"] - BASELINE,
                         "nev_age_s": None if not last_w else time.time() - last_w["recv_ts"],
                         "rank": (self.board or {}).get("row", {}) and self.board["row"].get("rank"), "teams": (self.board or {}).get("teams"),
                         "dsn_cost": ((self.board or {}).get("row") or {}).get("score", {}).get("dsn_downlink_cost")},
            "series": {"cash": [[p["tick"], p["cash"]] for p in self.pulses[::step]],
                       "debt": [[p["tick"], p["debt"]] for p in self.pulses[::step]],
                       "nev": [[w["tick"], w["nev"]] for w in self.whoamis if w["nev"] is not None]},
            "ledger": ledger[::-1][:200],
            "fills": self.fills[::-1][:200],
            "prices": prices,
            "feed": self.feed[::-1][:100],
            "spaceport": self.spaceport(),
            "health": {"kinds": dict(self.kinds), "last_seq": max((s[1] for s in self.seqs.values() if s[1] is not None), default=None),
                       "missing_seqs": missing, "permanent_gaps": self.gaps[-10:],
                       "seconds_since_packet": None if self.last_recv is None else time.time() - self.last_recv},
        }


PAGE = r"""<!doctype html><meta charset="utf-8"><title>ButtonsMissing economy</title>
<style>
body{font:14px system-ui,sans-serif;background:#11151a;color:#dde3ea;margin:16px}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:#8b98a8;margin:0 0 8px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:12px}
.card{background:#1a2028;border:1px solid #2a323d;border-radius:8px;padding:12px;overflow:auto;max-height:420px}
.wide{grid-column:1/-1}.kpis{display:flex;gap:28px;flex-wrap:wrap}
.kpi b{display:block;font-size:26px}.kpi span{color:#8b98a8}
table{border-collapse:collapse;width:100%}td,th{text-align:left;padding:3px 8px;border-bottom:1px solid #2a323d;vertical-align:top}
td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.bad{color:#ff6b6b;font-weight:600}.good{color:#5fd38d}.dim{color:#8b98a8}
canvas{width:100%;height:240px}.legend span{margin-right:14px}.sw{display:inline-block;width:10px;height:10px;margin-right:4px}
</style>
<div class="grid">
<div class="card wide"><div class="kpis" id="kpis"></div></div>
<div class="card wide"><h2>Cash, debt and NEV by tick</h2><div class="legend" id="lg1"></div><canvas id="c1"></canvas></div>
<div class="card wide"><h2>NEV by component (stacked), with total NEV as the white line <span id="src" class="dim"></span></h2><div class="legend" id="lg3"></div><canvas id="c3"></canvas></div>
<div class="card wide"><h2>Score impact per spend — estimate only: NEV is read every 15 s and other things happen between readings</h2><div id="impact"></div></div>
<div class="card wide"><h2>Decisions — expected NEV change by match end (tick 10,080) at default guesses; run python3 -m economy.decision NAME --p X for your own P</h2><div id="decisions"></div></div>
<div class="card"><h2>NEV formula terms and what we can measure</h2><div id="terms"></div></div>
<div class="card"><h2>Spend ledger (latest first; running total is all cash movement since $4M)</h2><div id="ledger"></div></div>
<div class="card"><h2>Events and messages (latest first)</h2><div id="feed"></div></div>
<div class="card"><h2>Market fills</h2><div id="fills"></div></div>
<div class="card"><h2>Fill price by tick, per commodity</h2><div class="legend" id="lg2"></div><canvas id="c2"></canvas></div>
<div class="card"><h2>Home spaceport</h2><div id="port"></div></div>
<div class="card"><h2>Recorder health</h2><div id="health"></div></div>
</div>
<script>
const $=id=>document.getElementById(id);
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const usd=v=>v==null?'–':(v<0?'-':'')+'$'+Math.abs(v).toLocaleString(undefined,{maximumFractionDigits:0});
const signed=v=>v==null?'–':`<span class="${v<0?'bad':'good'}">${v>=0?'+':''}${usd(v)}</span>`;
const COLORS=['#4ea1ff','#ff6b6b','#ffd166','#5fd38d','#c792ea','#ff9f5a','#7fdbca','#f78c6c','#b0b8c4'];
function chart(cv,lg,series){ // series: {name:[[x,y],...]}
  const names=Object.keys(series).filter(n=>series[n].length);
  $(lg).innerHTML=names.map((n,i)=>`<span><i class="sw" style="background:${COLORS[i%9]}"></i>${esc(n)}</span>`).join('')||'<span class="dim">no data yet</span>';
  const c=$(cv),r=devicePixelRatio||1,W=c.clientWidth,H=c.clientHeight;c.width=W*r;c.height=H*r;
  const g=c.getContext('2d');g.scale(r,r);g.clearRect(0,0,W,H);
  const pts=names.flatMap(n=>series[n]);if(!pts.length)return;
  let x0=Math.min(...pts.map(p=>p[0])),x1=Math.max(...pts.map(p=>p[0])),y0=Math.min(0,...pts.map(p=>p[1])),y1=Math.max(...pts.map(p=>p[1]));
  if(x1==x0)x1=x0+1;if(y1==y0)y1=y0+1;
  const L=80,B=22,T=8,X=x=>L+(x-x0)/(x1-x0)*(W-L-10),Y=y=>H-B-(y-y0)/(y1-y0)*(H-B-T);
  g.font='11px system-ui';g.fillStyle='#8b98a8';g.strokeStyle='#2a323d';
  for(let i=0;i<=4;i++){const y=y0+(y1-y0)*i/4;g.beginPath();g.moveTo(L,Y(y));g.lineTo(W-10,Y(y));g.stroke();g.textAlign='right';g.fillText(usd(y),L-6,Y(y)+4);}
  g.textAlign='left';g.fillText('tick '+x0,L,H-6);g.textAlign='right';g.fillText('tick '+x1,W-10,H-6);
  names.forEach((n,i)=>{g.strokeStyle=g.fillStyle=COLORS[i%9];g.lineWidth=2;g.beginPath();
    series[n].forEach((p,j)=>j?g.lineTo(X(p[0]),Y(p[1])):g.moveTo(X(p[0]),Y(p[1])));g.stroke();
    if(series[n].length<40)series[n].forEach(p=>{g.beginPath();g.arc(X(p[0]),Y(p[1]),2.5,0,7);g.fill();});});
}
function stack(cv,lg,d){ // d: {ticks, nev, parts:{name:[v,...]}}
  const names=Object.keys(d.parts),xs=d.ticks;
  $(lg).innerHTML=xs.length?names.map((n,i)=>`<span><i class="sw" style="background:${COLORS[i%9]}"></i>${esc(n)}</span>`).join('')+'<span><i class="sw" style="background:#fff"></i>NEV</span>':'<span class="dim">no NEV readings yet</span>';
  const c=$(cv),r=devicePixelRatio||1,W=c.clientWidth,H=c.clientHeight;c.width=W*r;c.height=H*r;
  const g=c.getContext('2d');g.scale(r,r);g.clearRect(0,0,W,H);if(!xs.length)return;
  const pos=xs.map(()=>0),neg=xs.map(()=>0),bands=names.map(n=>d.parts[n].map((v,j)=>{ // positives stack up, negatives stack down
    if(v>=0){const lo=pos[j];pos[j]+=v;return[lo,pos[j]];}const hi=neg[j];neg[j]+=v;return[neg[j],hi];}));
  let x0=xs[0],x1=xs[xs.length-1],y0=Math.min(0,...neg,...d.nev),y1=Math.max(...pos,...d.nev);if(x1==x0)x1=x0+1;if(y1==y0)y1=y0+1;
  const L=80,B=22,T=8,X=x=>L+(x-x0)/(x1-x0)*(W-L-10),Y=y=>H-B-(y-y0)/(y1-y0)*(H-B-T);
  g.font='11px system-ui';
  bands.forEach((b,i)=>{g.fillStyle=COLORS[i%9];g.globalAlpha=.8;g.beginPath();
    if(xs.length==1){g.fillRect(X(x0)-0,Y(b[0][1]),30,Y(b[0][0])-Y(b[0][1]));}
    else{b.forEach((v,j)=>j?g.lineTo(X(xs[j]),Y(v[1])):g.moveTo(X(xs[j]),Y(v[1])));for(let j=xs.length-1;j>=0;j--)g.lineTo(X(xs[j]),Y(b[j][0]));g.fill();}});
  g.globalAlpha=1;g.fillStyle='#8b98a8';g.strokeStyle='#2a323d';g.lineWidth=1;
  for(let i=0;i<=4;i++){const y=y0+(y1-y0)*i/4;g.beginPath();g.moveTo(L,Y(y));g.lineTo(W-10,Y(y));g.stroke();g.textAlign='right';g.fillText(usd(y),L-6,Y(y)+4);}
  g.textAlign='left';g.fillText('tick '+x0,L,H-6);g.textAlign='right';g.fillText('tick '+xs[xs.length-1],W-10,H-6);
  g.strokeStyle='#fff';g.lineWidth=2;g.beginPath();d.nev.forEach((v,j)=>j?g.lineTo(X(xs[j]),Y(v)):g.moveTo(X(xs[j]),Y(v)));g.stroke();
}
const table=(head,rows)=>rows.length?`<table><tr>${head.map(h=>`<th class="${h[1]||''}">${h[0]}</th>`).join('')}</tr>${rows.join('')}</table>`:'<span class="dim">nothing yet</span>';
async function tick(){
  let d;try{d=await (await fetch('/data')).json();}catch(e){$('kpis').innerHTML='<span class="bad">dashboard server not reachable</span>';return;}
  const h=d.headline,he=d.health,dead=he.seconds_since_packet==null||he.seconds_since_packet>30;
  $('kpis').innerHTML=[['Cash',usd(h.cash),signed(h.cash_change)+' vs $4M'],['Debt',usd(h.debt),''],
    ['NEV',usd(h.nev),signed(h.nev_change)+' vs $4M'+(h.nev_age_s!=null?` <span class="dim">(${Math.round(h.nev_age_s)}s old)</span>`:'')],
    ['Rank',h.rank!=null?'#'+h.rank:'–',h.teams?'of '+h.teams+' teams':''],['Paid for state pulls',h.dsn_cost!=null?`<span class="${h.dsn_cost>0?'bad':''}">${usd(h.dsn_cost)}</span>`:'–','metered telemetry/state reads'],
    ['Tick',h.tick??'–',h.ticks_left==null?'':(h.ticks_left<=600?'<span class="bad">END-GAME MODE: no new bids, no stockpile dumps, repay debt</span> ':'')+h.ticks_left+' ticks left'],['Recorder',dead?'<span class="bad">STALE</span>':'<span class="good">live</span>',he.seconds_since_packet==null?'no packets':Math.round(he.seconds_since_packet)+'s since last packet']]
    .map(k=>`<div class="kpi"><span>${k[0]}</span><b>${k[1]}</b><span>${k[2]}</span></div>`).join('');
  chart('c1','lg1',{Cash:d.series.cash,Debt:d.series.debt,NEV:d.series.nev});
  stack('c3','lg3',d.nev_parts);$('src').textContent='— '+d.nev_parts.source;
  $('impact').innerHTML=table([['Tick'],['Action'],['Cash change','n'],['NEV change','n'],['NEV read at ticks'],['Verdict (estimate)']],
    d.impact.map(r=>`<tr><td>${r.tick}</td><td>${esc(r.action)}</td><td class="n">${signed(r.cash_change)}</td><td class="n">${r.nev_change==null?'–':signed(r.nev_change)}</td><td class="dim">${r.window?r.window[0]+' → '+r.window[1]:'–'}</td><td class="${r.verdict=='raised score'?'good':r.verdict=='lowered score'?'bad':'dim'}">${r.verdict}</td></tr>`));
  $('decisions').innerHTML=d.decisions.error?`<span class="bad">${esc(d.decisions.error)}</span>`:table([['Decision'],['Verdict'],['Expected NEV change','n'],['P used','n'],['Break-even P','n'],['At P = 0.3 / 0.5 / 0.7 / 0.9']],
    d.decisions.rows.map(r=>`<tr><td>${esc(r.title)}</td><td class="${r.dnev==null?'bad':'good'}">${esc(r.verdict)}</td><td class="n">${r.dnev==null?'–':signed(r.dnev)}</td><td class="n">${r.p??'n/a'}</td><td class="n">${r.break_even==null?'n/a':r.break_even.toFixed(2)}</td><td class="dim">${r.sweep.map(x=>signed(x[2])).join(' / ')||'no probability involved'}</td></tr>`));
  $('terms').innerHTML=table([['NEV term'],['Field'],['Status']],d.terms.map(t=>`<tr><td>${esc(t[0])}</td><td class="dim">${esc(t[1])}</td><td class="${t[2].startsWith('measured')?'good':'bad'}">${esc(t[2])}</td></tr>`))
    ;
  $('ledger').innerHTML=table([['Tick'],['What happened'],['Amount','n'],['Running total','n']],
    d.ledger.map(r=>`<tr><td>${r.tick}</td><td class="${r.flag?'bad':''}">${esc(r.action)}</td><td class="n">${signed(r.amount)}</td><td class="n">${usd(r.total)}</td></tr>`));
  $('feed').innerHTML=table([['Tick'],['Type'],['Detail']],d.feed.map(e=>{
    const type=e.kind=='dm_received'?'DM from '+e.sender_id:(e.category||'event'),hot=/rfp|contract|settle/i.test(type+e.message);
    return `<tr><td>${e.tick}</td><td class="${e.severity=='critical'||e.severity=='error'?'bad':hot?'good':''}">${esc(type)}</td><td>${esc(e.message||((e.topic?e.topic+': ':'')+(e.body||'')))}</td></tr>`;}));
  $('fills').innerHTML=table([['Tick'],['Commodity'],['Price','n'],['Qty','n'],['Buyer'],['Seller']],
    d.fills.map(f=>`<tr><td>${f.tick}</td><td>${esc(f.commodity)}</td><td class="n">${usd(f.price)}</td><td class="n">${f.quantity}</td><td>${esc(f.buyer_id)}</td><td>${esc(f.seller_id)}</td></tr>`));
  chart('c2','lg2',d.prices);
  const p=d.spaceport,w=p.weather||{};
  $('port').innerHTML=table([['',''],['','']],[['Spaceport',esc(p.id)+(p.name?' — '+esc(p.name):'')],['Region',esc(p.region)],
    ['Propellant cost multiplier',p.propellant_cost_mult??'–'],['Manufacturing cost multiplier',p.manufacturing_cost_mult??'–'],
    ['Launch azimuth corridor',p.min_azimuth_deg!=null?p.min_azimuth_deg+'° to '+p.max_azimuth_deg+'°':'–'],
    ['Weather clearance',`<span class="${w.clearance=='scrub'?'bad':w.clearance=='clear'?'good':''}">${esc(w.clearance||'–')}</span>`],
    ['Lightning risk',w.lightning_risk??'–'],['Wind shear (m/s)',w.wind_shear_ms??'–'],['Note',esc(p.note||'')]]
    .filter(r=>r[1]!=='').map(r=>`<tr><td class="dim">${r[0]}</td><td>${r[1]}</td></tr>`));
  $('health').innerHTML=table([['',''],['','']],[['Seconds since last packet',`<span class="${dead?'bad':'good'}">${he.seconds_since_packet==null?'no packets recorded':he.seconds_since_packet.toFixed(0)}</span>`],
    ['Last seq',he.last_seq??'–'],['Missing seqs in file',`<span class="${he.missing_seqs?'bad':''}">${he.missing_seqs}</span>`],
    ['Permanent gaps',he.permanent_gaps.length?`<span class="bad">${he.permanent_gaps.map(g=>`seq ${g.from_seq}–${g.to_seq} (${esc(g.reason)})`).join('<br>')}</span>`:'none'],
    ...Object.entries(he.kinds).sort().map(([k,v])=>[esc(k),v])].map(r=>`<tr><td class="dim">${r[0]}</td><td>${r[1]}</td></tr>`));
}
tick();setInterval(tick,5000);
</script>"""


def serve(port: int = 8050):
    state = State()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/data":
                body, ctype = json.dumps(state.snapshot()).encode(), "application/json"
            else:
                body, ctype = PAGE.encode(), "text/html; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    print(f"dashboard on http://127.0.0.1:{port}  (reads {DATA}, no game API calls)")
    HTTPServer = ThreadingHTTPServer
    HTTPServer.daemon_threads = True
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    serve(int(sys.argv[1]) if len(sys.argv) > 1 else 8050)
