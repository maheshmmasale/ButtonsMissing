"""Launch go/no-go for the CFO: GO / WAIT / NO-GO, expected change in NEV, and the conditions to launch.

    python3 -m economy.launch_decision                 one-screen verdict        (run from economy/)
    python3 -m economy.launch_decision --watch         re-check every tick, print on change, bell on GO
    python3 -m economy.launch_decision --p 0.7 --cost 250000 --floor 1000000

Reads local files only (see economy.launch_inputs). No game API calls.

  dNEV = P x value_if_success - (1 - P) x value_lost_if_failure - cost + P x earnings_to_match_end

The money model is economy.nev_model.launch_econ, shared with economy.decision. Earnings run to match end (economy.horizon)
and are weighted by P because a failed launch earns nothing.
Tags: MEASURED (recorded data), CATALOG (server catalog on disk), ESTIMATE (team number), GUESS (ours), MANUAL (flag).
"""
import argparse
import time
from dataclasses import dataclass

from . import launch_inputs as li
from .horizon import ticks_left as horizon_ticks_left
from .nev_model import INSURANCE_BREAK_EVEN_P_FAIL, LAUNCH_COST_USD, launch_econ

P_GRID = (0.3, 0.5, 0.7, 0.9)


@dataclass
class Config:
    p: float = 0.9                    # MEASURED-ish: 2/2 HITL orbits (264x297, 268x305 km w/ 10 t) + live flt-38077 266.8x282.5 km (#47)
    cost: float = LAUNCH_COST_USD     # MEASURED: one launch ALL-IN, rocket + fuel, from receipts ($248,861 lifter + $132,878 fuel). Payload is separate.
    payload_build: float | None = None   # CATALOG when None: compute sat build cost (economy.payback)
    insured: bool = False             # payload built with insured:true (8% premium, 45% back on loss)
    floor: float = 1_000_000          # GUESS: cash to keep after launch for a rebuild plus a second attempt
    azimuth: float = 87.5             # MEASURED: inc 2.5 deg = leo_equatorial shell; flown by both HITL orbits and flt-38077 (#47)
    max_lightning: float = 0.10       # GUESS
    max_wind_ms: float = 20.0         # GUESS: the sim's "scrub" override case is >= 52 m/s; jet-stream amplitude is 26
    max_cloud: float = 0.60           # GUESS
    rev_per_tick: float | None = None    # ESTIMATE when None: compute sat at current sector price (economy.payback)
    ticks_to_revenue: int = 5         # GUESS
    software_bound: bool = False      # MANUAL override once the flight team confirms
    site_bound: bool = False          # MANUAL override: orbit survival (step_site) program bound to this rocket
    site_qualified: bool = False      # MANUAL only: survival program passed the autonomy stand (issue 45)
    # shortcut: payload is a manual flag, nothing in the recorded stream shows cargo on the pad; read it from telemetry once a field is known
    payload_aboard: bool = False      # MANUAL only: a revenue payload is on the rocket (the first flight carried 0 t)
    fuel_cost: float | None = None    # CATALOG when None: shortfall priced at home-hub prices


def _defaults(cfg: Config) -> tuple[float, float, list]:
    """(rev_per_tick, fuel_cost_full_load, payload_build, price_tick, notes) from economy.payback when the catalog is on disk."""
    try:
        from .payback import evaluate, load
        cat, sectors, tick = load()
        r = evaluate("Compute sat, LEO", cat, sectors, tick)
        return r["rev_per_tick"], r["fuel_usd"], r["build_usd"], tick, []
    except Exception as exc:
        return 0.0, 0.0, 0.0, None, [f"payback defaults unavailable ({exc}); revenue, fuel and payload cost set to 0, pass --rev, --fuel-cost and --payload-build"]


def decide(g: dict, cfg: Config, now: float | None = None) -> dict:
    now = now or time.time()
    tick_now, spt = g["tick_now"].value, g["seconds_per_tick"].value
    hard, soft, warn = [], [], list(g.get("_notes", []))
    conditions = []

    def need(key, use_stale=False):
        """Value of an input, or None with a loud warning when it is missing or stale.
        use_stale=True returns the old value (still with the warning) where dropping it would understate risk."""
        inp = g[key]
        if inp.missing:
            warn.append(f"MISSING {key}: {inp.note}")
            return None
        if li.stale(inp, tick_now):
            warn.append(f"STALE {key}: read at tick {inp.tick}, now about {tick_now} ({tick_now - inp.tick} ticks old)"
                        + ("; using the old value" if use_stale else ""))
            return inp.value if use_stale else None
        return inp.value

    def gate(bucket, ok, text):
        conditions.append(("ok " if ok else "FAIL") + " " + text)
        if not ok:
            bucket.append(text)

    # ---- money
    rev_default, fuel_full, build_default, price_tick, notes = _defaults(cfg)
    warn += notes
    rev = cfg.rev_per_tick if cfg.rev_per_tick is not None else rev_default
    if cfg.rev_per_tick is None and price_tick is not None and tick_now is not None and tick_now - price_tick > 100:
        warn.append(f"STALE sector prices: revenue uses prices from tick {price_tick}, {tick_now - price_tick} ticks old; "
                    "run python3 -m economy.market_watch or pass --rev")
    fuel_t = need("fuel_total_t")
    fuel_needed = sum(li.FUEL_NEEDED_T.values())
    shortfall = None if fuel_t is None else max(0.0, 1 - fuel_t / fuel_needed)
    fuel_cost = cfg.fuel_cost if cfg.fuel_cost is not None else fuel_full * (shortfall if shortfall is not None else 1.0)
    payload = cfg.payload_build if cfg.payload_build is not None else build_default
    ticks_left = horizon_ticks_left(tick_now, cfg.ticks_to_revenue) if tick_now is not None else 0.0
    econ = lambda p: launch_econ(p, payload, rev, ticks_left, launch_cost=cfg.cost, insured=cfg.insured)
    e = econ(cfg.p)
    total_cost = e["cost"]            # rocket + fuel (all-in, fuel_cost is shown for the buyer but is already inside it) + payload build
    cash = need("cash_usd")
    gate(hard, cash is not None and cash - total_cost >= cfg.floor,
         f"cash after launch >= ${cfg.floor:,.0f} floor (cash {'unknown' if cash is None else f'${cash:,.0f}'}, cost ${total_cost:,.0f})")

    # ---- readiness
    gate(hard, bool(need("rocket_present")), "rocket on the pad, not in transit")
    gate(hard, fuel_t is not None and fuel_t >= 0.995 * fuel_needed,
         f"fuel loaded >= {fuel_needed:.0f} t total (have {'unknown' if fuel_t is None else f'{fuel_t:.1f} t'}; need 415 LOX / 91 LCH4 / 16 LH2)")
    bound = cfg.software_bound or bool(need("software_bound"))
    gate(hard, bound, "ascent flight software bound" + (" (MANUAL flag)" if cfg.software_bound else ""))
    # The first lifter reached orbit and was lost 84 ticks later with no survival program bound before launch.
    gate(hard, cfg.site_bound or bool(need("site_autonomy_bound")),
         "orbit survival program (step_site) bound to the rocket BEFORE launch" + (" (MANUAL flag)" if cfg.site_bound else ""))
    gate(hard, cfg.site_qualified, "survival program passed the autonomy stand, confirmed by flight team with --site-qualified (issue 45)")
    gate(hard, cfg.payload_aboard, "revenue payload aboard, confirmed by flight team with --payload-aboard (first flight carried none)")
    lo, hi = need("min_azimuth_deg"), need("max_azimuth_deg")
    gate(hard, lo is not None and hi is not None and lo <= cfg.azimuth <= hi,
         f"planned azimuth {cfg.azimuth:.1f} deg inside corridor {lo}..{hi} deg")

    # ---- weather: clearance is clear | caution | scrub (/docs/physics; all three seen in our recording)
    clearance = need("clearance")
    gate(hard, clearance in ("clear", "caution"), f"weather clearance is not scrub (now {clearance or 'unknown'})")
    for key, limit, unit in (("lightning_risk", cfg.max_lightning, ""), ("wind_shear_ms", cfg.max_wind_ms, " m/s"), ("cloud_cover", cfg.max_cloud, "")):
        v = need(key)
        gate(soft, v is not None and v <= limit, f"{key} <= {limit}{unit} (now {'unknown' if v is None else round(v, 2)}; threshold is a GUESS)")
    if g["qualification_runs_passed"].missing:
        warn.append("MISSING qualification_runs_passed: " + g["qualification_runs_passed"].note)

    # ---- expected value
    # The all-in cost already pays for the rocket, so fleet value is NOT subtracted as well: that would count the rocket twice.
    value_success, value_lost, earnings, d_nev, breakeven = e["value_success"], e["value_lost"], e["earnings"], e["d_nev"], e["breakeven"]
    grid = {p: econ(p)["d_nev"] for p in P_GRID}
    flips = min(grid.values()) < 0 < max(grid.values())
    if d_nev <= 0:
        hard.append(f"expected dNEV is negative at P={cfg.p:.2f} (break-even P is {breakeven:.2f})")

    # ---- verdict and window
    verdict = "NO-GO" if hard else "WAIT" if soft else "GO"
    eta_ticks = need("next_clear_eta_ticks")
    window = None
    if soft or clearance == "scrub":   # show the window even when a hard gate also fails
        if eta_ticks and spt:
            window = f"earliest likely window: tick {tick_now + eta_ticks} at about {time.strftime('%H:%M:%S', time.localtime(now + eta_ticks * spt))} ({eta_ticks} ticks)"
        else:
            window = "no clear-weather ETA from the server (next_clear_eta_ticks is 0 or unknown); re-check each tick"
    return {"verdict": verdict, "hard": hard, "soft": soft, "warn": warn, "conditions": conditions, "window": window,
            "d_nev": d_nev, "breakeven": breakeven, "grid": grid, "flips": flips, "tick": tick_now, "spt": spt,
            "terms": {"P(success)": cfg.p, "value_if_success": value_success, "value_lost_if_failure": value_lost,
                      "launch_cost": cfg.cost, "payload_build": payload, "fuel_still_to_buy": fuel_cost, "earnings_to_match_end": earnings,
                      "rev_per_tick": rev, "earning_ticks": ticks_left}}


def launch_receipts(g: dict, cfg: Config) -> str:
    """Compare what launch-related receipts say against the estimate."""
    import re
    hits = [r for r in g["receipts"].value or [] if r.get("ok") and re.search(r"launch|refuel|bought|built|design", r.get("summary") or "", re.I)]
    if not hits:
        return "No launch-related receipts recorded yet, so the $%s estimate is unchecked." % f"{cfg.cost:,.0f}"
    lines = []
    for r in hits[-5:]:
        m = re.search(r"cost=\$([\d,.]+)", r["summary"])
        diff = f" -> ${float(m.group(1).replace(',', '')) - cfg.cost:+,.0f} vs estimate" if m else ""
        lines.append(f"  tick {r['tick']}: {r['summary'][:110]}{diff}")
    return "Launch-related receipts (stated cost vs the $%s estimate):\n%s" % (f"{cfg.cost:,.0f}", "\n".join(lines))


def render(r: dict, g: dict, cfg: Config) -> str:
    t = r["terms"]
    out = [f"VERDICT: {r['verdict']}    (tick {r['tick']}, {time.strftime('%H:%M:%S')}, {r['spt'] or 0:.2f} s/tick)"]
    if r["hard"]:
        out += ["NO-GO because:"] + [f"  - {x}" for x in r["hard"]]
    if r["soft"]:
        out += ["WAIT because:"] + [f"  - {x}" for x in r["soft"]]
    if r["window"]:
        out.append(r["window"])
    out += ["", "Launch when ALL of these hold:"] + [f"  {c}" for c in r["conditions"]] + [f"  {'ok ' if r['d_nev'] > 0 else 'FAIL'} expected dNEV > 0, i.e. P(success) >= {r['breakeven']:.2f}"]
    out += ["", f"Expected dNEV at P={t['P(success)']:.2f} (GUESS): ${r['d_nev']:+,.0f}      break-even P(success): {r['breakeven']:.2f}",
            "  " + "   ".join(f"P={p}: ${v:+,.0f}" for p, v in r["grid"].items())]
    if r["flips"]:
        out.append("  Verdict depends on P(success): confirm with flight team.")
    out += [f"  value if success   ${t['value_if_success']:>12,.0f}  payload booked at build x 0.8 (MEASURED appraisal) x 1.10; rocket expended",
            f"  lost if failure    ${t['value_lost_if_failure']:>12,.0f}  negative = kept: wreck at build x 0.8 x 0.05" + (", plus 45% insurance payout" if cfg.insured else ""),
            f"  launch cost        ${t['launch_cost']:>12,.0f}  MEASURED all-in: rocket + fuel (receipts)",
            f"  payload build      ${t['payload_build']:>12,.0f}  CATALOG compute sat" + (", plus 8% insurance premium" if cfg.insured else ""),
            f"  fuel still to buy  ${t['fuel_still_to_buy']:>12,.0f}  CATALOG home-hub prices x shortfall; already inside the launch cost, not added",
            f"  earnings to end    ${t['earnings_to_match_end']:>12,.0f}  ESTIMATE ${t['rev_per_tick']:,.0f}/tick x {t['earning_ticks']:,.0f} ticks to match end (compute sat, today's price)",
            f"  Insuring the payload pays when P(failure) > {INSURANCE_BREAK_EVEN_P_FAIL:.1%}; at P(success)={t['P(success)']:.2f} it " + ("pays" if 1 - t['P(success)'] > INSURANCE_BREAK_EVEN_P_FAIL else "does not pay") + " (--insured).",
            "", launch_receipts(g, cfg)]
    if r["warn"]:
        out += ["", "DATA WARNINGS:"] + [f"  ! {w}" for w in r["warn"]]
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Launch go/no-go from local data")
    ap.add_argument("--p", type=float, default=Config.p, help="P(success), GUESS")
    ap.add_argument("--cost", type=float, default=Config.cost)
    ap.add_argument("--floor", type=float, default=Config.floor)
    ap.add_argument("--azimuth", type=float, default=Config.azimuth)
    ap.add_argument("--rev", type=float, default=None, help="revenue per tick once in orbit")
    ap.add_argument("--payload-build", type=float, default=None, help="payload build cost; default: compute sat from the catalog")
    ap.add_argument("--insured", action="store_true", help="payload is built insured (8%% premium, 45%% back on loss)")
    ap.add_argument("--fuel-cost", type=float, default=None)
    ap.add_argument("--software-bound", action="store_true", help="flight team confirmed the ascent program is bound")
    ap.add_argument("--site-bound", action="store_true", help="flight team confirmed the orbit survival program is bound")
    ap.add_argument("--site-qualified", action="store_true", help="flight team confirmed it passed the autonomy stand")
    ap.add_argument("--payload-aboard", action="store_true", help="flight team confirmed a revenue payload is on the rocket")
    ap.add_argument("--watch", action="store_true")
    a = ap.parse_args(argv)
    cfg = Config(p=a.p, cost=a.cost, floor=a.floor, azimuth=a.azimuth, rev_per_tick=a.rev, payload_build=a.payload_build, insured=a.insured,
                 fuel_cost=a.fuel_cost, software_bound=a.software_bound, site_bound=a.site_bound, site_qualified=a.site_qualified,
                 payload_aboard=a.payload_aboard)
    if not a.watch:
        g = li.gather()
        print(render(decide(g, cfg), g, cfg))
        return
    last = None
    while True:
        g = li.gather()
        r = decide(g, cfg)
        # gate text carries live numbers in brackets; compare without them so we print on real changes only
        key = (r["verdict"], tuple(x.split(" (")[0] for x in r["hard"] + r["soft"]))
        if key != last:
            print(("\a" if r["verdict"] == "GO" else "") + "\n" + render(r, g, cfg), flush=True)
        last = key
        time.sleep(r["spt"] or 2.5)


if __name__ == "__main__":
    main()
