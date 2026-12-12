"""Decision machine: "should we do X?" as expected change in NEV by the 3:00 PM PT deadline.

    python3 -m economy.decision launch_now --p 0.6        (from economy/)
    python3 -m economy.decision recover_stage1 --p 0.5
    python3 -m economy.decision buy_fuel
    python3 -m economy.decision all

Reads only data/ (recorder output). No game API calls.

    Expected dNEV = P(success) x value_if_success
                  - (1 - P(success)) x value_lost_if_failure
                  - cost
                  + expected_earnings_before_deadline      (= P x revenue/tick x earning ticks)

Every input is a Num with a source tag:
    MEASURED  read from data/ (stream, leaderboard row, catalog as served by the live server)
    SPEC      stated in /docs/physics, /docs/actions or /quickstart
    GUESS     ours; replace it with a real number when the flight team has one

UNRESOLVED SPEC QUESTIONS (each one is a GUESS below)
 1. How is hardware appraised? We assume appraised = build cost x salvage_value_factor (0.8), because the
    lifter's fleet_value fits that pattern. The spec only gives the 1.10x (active) and 0.05x (wreck) multipliers.
 2. The launch cost is taken to include the rocket (Ryan), so a failed launch loses cost minus the 0.05x wreck
    residual and the lifter's fleet_value is not subtracted again. The $250k is all-in (rocket + fuel).
 3. Build cost stacking: import_cost x manufacturing_cost_mult x earth_import_markup (from economy.payback). Unverified.
 4. Stage 1's share of the lifter build cost, and what a recovered booster is booked at in NEV.
 5. Ticks from launch to first revenue.
 6. Whether a scrub-weather launch is refused or just riskier without weather_override (spec: aborts safely on pad).
"""
import argparse
import json
import math
import statistics
import time
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from . import payback
from .costs import AMM_K, EARTH_ASK_MULT, amm_avg_multiplier

DATA = payback.DATA
ACTIVE_MULT, WRECK_MULT = 1.10, 0.05          # SPEC /docs/physics section 6
BOOSTER_DISCOUNT = 0.62                       # SPEC /docs/actions: recovered core cuts next Stage 1 build by 62%
TRANSFER_USD_PER_T_KM = 0.08                  # SPEC /docs/actions earth_surface_transfer
FLIGHT_STAND_USD = 2_000                      # SPEC /docs/protocol
PAYLOAD = "Compute sat, LEO"                  # design from economy.payback; fits the starter lifter
SWEEP = (0.3, 0.5, 0.7, 0.9)
LAUNCH_COST_USD = 250_000                     # Ryan, 12 Dec: one launch all-in, rocket + fuel. Not from data or docs.


@dataclass
class Num:
    value: float
    tag: str      # MEASURED | SPEC | GUESS
    why: str

    def __str__(self):
        return f"{self.value:>14,.2f}  {self.tag:8} {self.why}"


def expected_delta_nev(p, value_if_success, value_lost_if_failure, cost, earnings_if_success):
    return p * value_if_success - (1 - p) * value_lost_if_failure - cost + p * earnings_if_success


def break_even(value_if_success, value_lost_if_failure, cost, earnings_if_success, versus=0.0):
    """P(success) at which the decision's dNEV equals `versus` (None if it never does)."""
    slope = value_if_success + value_lost_if_failure + earnings_if_success
    return None if slope <= 0 else (versus + value_lost_if_failure + cost) / slope


# ----------------------------------------------------------------------------- live inputs
def _jsonl(name, last=None):
    path = DATA / name
    if not path.exists():
        return []
    lines = path.read_text().splitlines()
    return [json.loads(l) for l in (lines[-last:] if last else lines)]


def seconds_per_tick(rows):
    """Median real seconds between consecutive ticks in the stream (ignores recorder restarts)."""
    p = [(r["packet"]["tick"], r["recv_ts"]) for r in rows if r["packet"]["kind"] == "telemetry_pulse"]
    d = [(b[1] - a[1]) / (b[0] - a[0]) for a, b in zip(p, p[1:]) if b[0] > a[0] and 0.5 < b[1] - a[1] < 20]
    return statistics.median(d) if len(d) >= 5 else None


def default_p(weather: dict):
    """GUESS for launch success, shown with its reasoning. Always overridable with --p."""
    base, why = 0.5, ["0.50 base: first flight, empty flight computer, no test-stand pass visible in recorder data"]
    clearance = weather.get("clearance")
    factor = {"clear": 1.0, "caution": 0.85, "scrub": 0.0}.get(clearance, 0.85)
    why.append(f"x{factor:.2f} weather clearance '{clearance}'" + (" (scrub aborts on the pad)" if clearance == "scrub" else ""))
    risk = weather.get("lightning_risk") or 0
    if risk:
        factor *= 1 - risk
        why.append(f"x{1 - risk:.2f} lightning_risk {risk}")
    if (weather.get("wind_shear_ms") or 0) > 30:
        factor *= 0.9
        why.append(f"x0.90 wind_shear {weather['wind_shear_ms']} m/s over 30")
    return Num(round(base * factor, 2), "GUESS", "; ".join(why))


def live_inputs(now=None):
    cat, sectors, _ = payback.load()
    rows = _jsonl("stream.jsonl", last=400)
    pulse = next(r["packet"] for r in reversed(rows) if r["packet"]["kind"] == "telemetry_pulse")
    score = (_jsonl("leaderboard.jsonl", last=1) or [{}])[-1].get("row", {}).get("score", {})
    tick, weather = pulse["tick"], pulse["data"].get("home_weather") or {}
    spt = seconds_per_tick(rows)
    now = now or datetime.now(ZoneInfo("America/Los_Angeles"))
    deadline = now.replace(hour=15, minute=0, second=0, microsecond=0)
    secs_left = max(0.0, (deadline - now).total_seconds())
    company, home = cat["economy"]["company"], pulse["data"]["home_spaceport_id"]
    port = next(s for s in cat["earth_spaceports"] if s["id"] == home)
    design = payback.evaluate(PAYLOAD, cat, sectors, tick)
    hubs, fuel_t = cat["spot_prices_by_hub"], payback.FUEL_LOAD_T

    def fuel_cost(hub):   # hub mid price already includes that spaceport's propellant multiplier
        return sum(hubs[hub][c] * EARTH_ASK_MULT * amm_avg_multiplier(t, AMM_K["propellant"]) * t for c, t in fuel_t.items())

    lifter_value = score.get("fleet_value") or 0
    lifter_build = lifter_value / company["salvage_value_factor"]
    spt_num = Num(spt or payback.SECONDS_PER_TICK, "MEASURED" if spt else "GUESS", "median seconds per tick in the recorded stream")
    return {
        "tick": tick, "weather": weather, "home": home, "ports": cat["earth_spaceports"], "hubs": hubs, "fuel_t": fuel_t,
        "age_s": time.time() - rows[-1]["recv_ts"],
        "cash": Num(pulse["data"]["cash"], "MEASURED", "latest telemetry_pulse.cash"),
        "sec_per_tick": spt_num,
        "ticks_left": Num(secs_left / spt_num.value, "MEASURED", f"{secs_left / 60:.0f} min to 3:00 PM PT at {spt_num.value:.2f} s/tick; earnings after that count 0"),
        "propellant_mult": Num(port["propellant_cost_mult"], "MEASURED", f"catalog earth_spaceports[{home}].propellant_cost_mult"),
        "manufacturing_mult": Num(port["manufacturing_cost_mult"], "MEASURED", f"catalog earth_spaceports[{home}].manufacturing_cost_mult"),
        "payload_build": Num(design["build_usd"], "GUESS", f"{PAYLOAD}: catalog import_cost x manufacturing mult x earth_import_markup (stacking unverified)"),
        "fuel_home": Num(fuel_cost(home), "MEASURED", "full load at home hub price x 1.07 ask (SPEC) x size impact (formula inferred)"),
        "rev_per_tick": Num(design["rev_per_tick"], "MEASURED", "4.5 PFLOPs x current sector price incl. our own supply (curve is SPEC)"),
        "lifter_value": Num(lifter_value, "MEASURED", "leaderboard score.fleet_value (the starter lifter)"),
        "payload_appraised": Num(design["build_usd"] * company["salvage_value_factor"], "GUESS", "build cost x salvage_value_factor 0.8 (open question 1)"),
        "ticks_to_revenue": Num(5, "GUESS", "ticks from launch to first revenue (open question 5)"),
        "stage1_build": Num(0.5 * lifter_build, "GUESS", f"half of lifter build ${lifter_build:,.0f} (fleet_value / 0.8); open question 4"),
        "booster_booked": Num(0.5 * lifter_build * company["salvage_value_factor"], "GUESS", "recovered booster in NEV = Stage 1 build x 0.8 (open question 4)"),
        "landing_dev_cost": Num(5 * FLIGHT_STAND_USD, "GUESS", "5 extra flight-stand runs at $2,000 (SPEC price) to qualify the landing script"),
        "rebuilds_before_deadline": Num(1, "GUESS", "Stage 1 rebuilds we would actually do before 3:00 PM"),
        "launch_cost": Num(LAUNCH_COST_USD, "GUESS", "Ryan: one launch all-in, rocket + fuel; nothing else is added on top"),
        "p_default": default_p(weather),
    }


# ----------------------------------------------------------------------------- decisions
def _result(title, options, p, p_label, sweep_fn, break_evens, inputs, notes=()):
    """options: {name: dNEV}. Picks the best, and checks whether the pick changes across SWEEP."""
    best = max(options, key=options.get)
    sweep = [(q, *max(sweep_fn(q).items(), key=lambda kv: kv[1])) for q in SWEEP] if sweep_fn else []
    flips = len({name for _, name, _ in sweep}) > 1
    return {"title": title, "options": options, "best": best, "dnev": options[best], "p": p, "p_label": p_label,
            "sweep": sweep, "flips": flips, "break_evens": break_evens, "inputs": inputs, "notes": list(notes),
            "verdict": "Depends on P(success); decide with the flight team" if flips else best}


def launch_now(inp, p=None, wait_ticks=None, p_wait=None, cash_floor=None):
    """Build and launch the compute sat now, wait for clearer weather, or don't launch."""
    # p is P(success) in clear weather; today's weather factor (GUESS, see default_p) is applied on top for "now"
    p = 0.5 if p is None else p
    weather = inp["weather"]
    scrub = weather.get("clearance") == "scrub"
    if wait_ticks is None:
        wait_ticks = (weather.get("next_clear_eta_ticks") or 0) or 120          # GUESS: 120 ticks if already clear
    no_forecast = not (weather.get("next_clear_eta_ticks") or 0)                # already "clear": no data on a better window
    wf = inp["p_default"].value / 0.5                                           # weather part of the default guess
    success = inp["payload_appraised"].value * ACTIVE_MULT
    # The launch cost already includes rocket and fuel (Ryan, 12 Dec), so a failure loses only what was spent, minus the
    # 0.05x wreck residual. Do NOT add fleet value here: that would count the rocket twice.
    lost = -inp["payload_appraised"].value * WRECK_MULT
    cost = inp["launch_cost"].value                      # all-in: no separate fuel or build line
    earn = lambda delay: inp["rev_per_tick"].value * max(0.0, inp["ticks_left"].value - inp["ticks_to_revenue"].value - delay)

    now_name = "Launch now: scrubbed on the pad, nothing happens" if scrub else "Launch now"

    def options(q):
        # waiting until the forecast clear tick removes the weather penalty; with no forecast, assume weather as now
        qw = p_wait if p_wait is not None else q * (wf if no_forecast else 1)
        return {now_name: 0.0 if scrub else expected_delta_nev(q * wf, success, lost, cost, earn(0)),   # SPEC: scrub aborts safely
                f"Wait {wait_ticks:.0f} ticks, then launch": expected_delta_nev(qw, success, lost, cost, earn(wait_ticks)),
                "Do not launch": 0.0}

    opts = options(p)
    wait_value = list(opts.values())[1]
    floor = cash_floor if cash_floor is not None else inp["fuel_home"].value + FLIGHT_STAND_USD
    notes = [f"Waiting {wait_ticks:.0f} ticks gives up ${inp['rev_per_tick'].value * wait_ticks:,.0f} of revenue if the launch works."]
    cash_after = inp["cash"].value - cost
    notes.append(f"Cash after spending: ${cash_after:,.0f}; floor ${floor:,.0f} (one refuel + one stand run): " + ("OK" if cash_after >= floor else "BELOW FLOOR"))
    if wf < 1 and no_forecast and p_wait is None:
        notes.append(f"Weather is 'clear' but multiplies P by {wf:.2f} (GUESS): {inp['p_default'].why.split('; ', 1)[1]}. "
                     "No forecast of a better window, so waiting is assumed to face the same weather. Pass --p-wait if you know better.")
    elif wf < 1:
        notes.append(f"Weather now multiplies P by {wf:.2f} (GUESS): {inp['p_default'].why.split('; ', 1)[1]}. Next clear in {weather.get('next_clear_eta_ticks')} ticks.")
    elif p_wait is None:
        notes.append("Weather is already clear, so waiting changes nothing but the clock. Pass --p-wait if waiting buys a better-tested rocket.")
    be_now = break_even(success, lost, cost, earn(0))
    be_wait = break_even(success, lost, cost, earn(0), versus=wait_value)
    return _result("Launch compute sat now vs. wait", opts, p, "launch succeeds", options, {
        "Launch beats not launching above": None if scrub else be_now / wf,
        "Launch now beats waiting above": be_wait / wf if p_wait is not None and not scrub else None,
    }, {k: inp[k] for k in ("launch_cost", "payload_appraised", "rev_per_tick", "ticks_left",
                             "ticks_to_revenue", "manufacturing_mult", "propellant_mult", "cash", "p_default")}, notes)


def recover_stage1(inp, p=None):
    """Try to land Stage 1 vs. expend it. A failed landing loses nothing extra: the booster was gone either way."""
    p = 0.5 if p is None else p
    discount = BOOSTER_DISCOUNT * inp["stage1_build"].value * inp["rebuilds_before_deadline"].value
    success = max(discount, inp["booster_booked"].value)     # use it for a rebuild or keep it on the books, not both
    cost = inp["landing_dev_cost"].value
    options = lambda q: {"Recover Stage 1": expected_delta_nev(q, success, 0.0, cost, 0.0), "Expend Stage 1": 0.0}
    notes = [f"Worth ${success:,.0f} if it lands: the larger of the 62% rebuild discount (${discount:,.0f}) and its booked value (${inp['booster_booked'].value:,.0f}).",
             "Not priced: flight-team time, and reusable hardware adds up to 4.5 t to Stage 1 (SPEC) which cuts payload margin."]
    return _result("Recover Stage 1 vs. expend it", options(p), p, "landing succeeds", options,
                   {"Recovery beats expending above": break_even(success, 0.0, cost, 0.0)},
                   {k: inp[k] for k in ("stage1_build", "booster_booked", "landing_dev_cost", "rebuilds_before_deadline")}, notes)


def km(a, b):
    """Great-circle distance between two spaceports (earth radius 6,371 km, SPEC)."""
    la1, lo1, la2, lo2 = map(math.radians, (a["lat_deg"], a["lon_deg"], b["lat_deg"], b["lon_deg"]))
    return 6371.0 * math.acos(min(1.0, math.sin(la1) * math.sin(la2) + math.cos(la1) * math.cos(la2) * math.cos(lo1 - lo2)))


def buy_fuel(inp, p=None):
    """Buy the fuel load at home vs. the best other spaceport plus surface shipping. No probability involved."""
    home = next(s for s in inp["ports"] if s["id"] == inp["home"])
    tonnes = sum(inp["fuel_t"].values())
    scale = lambda port: inp["fuel_home"].value * port["propellant_cost_mult"] / home["propellant_cost_mult"]
    best = min((s for s in inp["ports"] if s["id"] != inp["home"]), key=lambda s: scale(s) + TRANSFER_USD_PER_T_KM * km(home, s) * tonnes)
    dist = km(home, best)
    shipping, away = TRANSFER_USD_PER_T_KM * dist * tonnes, scale(best)
    saving = inp["fuel_home"].value - away - shipping          # positive = buying elsewhere is cheaper
    options = {f"Buy at home ({home['id']})": 0.0, f"Buy at {best['id']} and ship {dist:,.0f} km": saving}
    notes = [f"Home: ${inp['fuel_home'].value:,.0f}. Away: ${away:,.0f} fuel + ${shipping:,.0f} shipping for {tonnes:.0f} t.",
             f"Shipping only pays within {max(0.0, (inp['fuel_home'].value - away) / (TRANSFER_USD_PER_T_KM * tonnes)):,.0f} km of a port this cheap; transit also takes 2-10 ticks (SPEC).",
             "No P(success) in this one: both sides are known prices, so there is no break-even probability."]
    return _result("Buy fuel at home vs. elsewhere + ship", options, None, None, None, {},
                   {"fuel_home": inp["fuel_home"], "propellant_mult": inp["propellant_mult"],
                    "away_mult": Num(best["propellant_cost_mult"], "MEASURED", f"catalog propellant_cost_mult at {best['id']}"),
                    "transfer_rate": Num(TRANSFER_USD_PER_T_KM, "SPEC", "USD per tonne-km, /docs/actions")}, notes)


DECISIONS = {"launch_now": launch_now, "recover_stage1": recover_stage1, "buy_fuel": buy_fuel}


# ----------------------------------------------------------------------------- output
def render(r, inp) -> str:
    money = lambda v: f"{'+' if v >= 0 else '-'}${abs(v):,.0f}"
    out = [f"== {r['title']} ==   tick {inp['tick']}, {inp['ticks_left'].value:,.0f} ticks to 3:00 PM PT, data {inp['age_s']:.0f}s old",
           f"VERDICT: {r['verdict']}" + ("" if r["flips"] else f"   (expected dNEV {money(r['dnev'])})")]
    out += [f"  {money(v):>14}  {name}" for name, v in r["options"].items()]
    if r["p"] is not None:
        out.append(f"P({r['p_label']}) used: {r['p']:.2f}   <- your input (--p); a GUESS unless the flight team measured it")
        if "p_default" in r["inputs"]:
            out.append(f"  in clear weather; with today's weather {r['inputs']['p_default'].value / 0.5 * r['p']:.2f}. GUESS basis: {r['inputs']['p_default'].why}")
    for label, v in r["break_evens"].items():
        if v is not None:
            out.append(f"Break-even: {label} P = {v:.2f}" if 0 <= v <= 1 else f"Break-even: {label} P = {v:.2f} (outside 0-1: the answer never flips)")
    if r["sweep"]:
        out.append("Sensitivity: " + " | ".join(f"P={q:.1f}: {name} {money(v)}" for q, name, v in r["sweep"]))
    out += [f"Note: {n}" for n in r["notes"]]
    out.append("Inputs:")
    out += [f"  {k:24}{v}" for k, v in r["inputs"].items() if k != "p_default"]
    return "\n".join(out)


def verdicts() -> list[dict]:
    """Current verdicts at default inputs, for the dashboard panel."""
    inp = live_inputs()
    out = []
    for fn in DECISIONS.values():
        r = fn(inp)
        out.append({"title": r["title"], "verdict": r["verdict"], "dnev": None if r["flips"] else r["dnev"], "p": r["p"],
                    "break_even": next((v for v in r["break_evens"].values() if v is not None), None),
                    "sweep": [[q, name, v] for q, name, v in r["sweep"]]})
    return out


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Expected change in NEV by 3:00 PM PT for a decision.")
    ap.add_argument("decision", choices=[*DECISIONS, "all"])
    ap.add_argument("--p", type=float, help="P(success): launch for launch_now, landing for recover_stage1")
    ap.add_argument("--p-wait", type=float, help="launch_now: P(success) if we wait")
    ap.add_argument("--wait-ticks", type=float, help="launch_now: how long we would wait")
    ap.add_argument("--cash-floor", type=float, help="launch_now: minimum cash to keep (default one refuel + one stand run)")
    a = ap.parse_args()
    if a.p is not None and not 0 <= a.p <= 1:
        ap.error("--p must be between 0 and 1")
    inp = live_inputs()
    for name in (DECISIONS if a.decision == "all" else [a.decision]):
        kw = {"wait_ticks": a.wait_ticks, "p_wait": a.p_wait, "cash_floor": a.cash_floor} if name == "launch_now" else {}
        print(render(DECISIONS[name](inp, a.p, **kw), inp), end="\n\n")
