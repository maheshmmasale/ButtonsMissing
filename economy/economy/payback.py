"""What does each revenue payload cost, earn and pay back? Real catalog prices, no API calls.

    python3 -m economy.payback            (from economy/)

Reads data/catalog.json (written by the recorder) and, if present, the newest line of
data/macro.jsonl (written by economy.market_watch) for current sector prices.

CONFIRMED from the catalog/docs: module prices, masses, power and heat figures, sector
base prices and capacities, the price curve P = base / (1 + 0.65 * Q / Q_cap), 4.5 PFLOPs
per compute_cluster, LEO/GEO beam coupling 0.62/1.00, sunlit fractions, tick count.
MEASURED: build cost = import_cost x 1.25, ONE multiplier, not 1.25 x 1.25 (tick 1904 receipt: lifter #2 cost $248,861 =
cost basis $199,088.90 x 1.25). INFERRED (marked below): transmitter output = power_gen_kw x 8.64 h x coupling x sunlit;
lifter replacement cost from fleet_value / salvage_value_factor.
"""
import json
from pathlib import Path

from .horizon import END_TICK, ticks_left

DATA = Path(__file__).resolve().parent.parent / "data"
HOME = "earth_pacific_sea_alpha"
MATCH_TICKS, SECONDS_PER_TICK, HOURS_PER_TICK = END_TICK, 2.5, 8.64   # 2.5 s/tick measured from the stream
LIFTER_LEO_T = 13.5
FUEL_LOAD_T = {"lox": 415, "lch4": 91, "lh2": 16}                    # full starter load (/quickstart)
SUNLIT = {"LEO": 0.66, "GEO": 0.97}                                  # /docs/physics section 5
COUPLING = {"LEO": 0.62, "GEO": 1.00}
SINK_K, RADIATOR_K4 = 255.0, 9.19e9                                  # LEO sink temperature; nameplate reject is reached at (T^4 - sink^4) = 9.19e9
MAX_BUS_K = {"orbital_compute": 335.0}                               # compute derates above 335 K; everything else 345 K
# INFERRED: demand capacity grows linearly, by this fraction over the whole match (catalog tick 432: 91.62 = 90 x (1 + 0.42 x 432/10080))
CAP_GROWTH = {"orbital_compute": 0.42, "beamed_energy": 0.40}

# name: (orbit, sector, {module: count}). Solar is sized so average power covers the draw in eclipse-averaged LEO.
DESIGNS = {
    "Compute sat, LEO": ("LEO", "orbital_compute", {"frame_orbital": 1, "compute_cluster": 1, "solar_array": 3, "radiator": 2}),
    "Power sat, LEO": ("LEO", "beamed_energy", {"frame_orbital": 1, "solar_power_transmitter": 1, "radiator": 1}),
    "Power sat, GEO": ("GEO", "beamed_energy", {"frame_orbital": 1, "solar_power_transmitter": 1, "radiator": 1}),
}


def load():
    cat = json.loads((DATA / "catalog.json").read_text())
    sectors, tick = cat["macro_economy"]["sectors"], cat["tick"]
    macro = DATA / "macro.jsonl"
    if macro.exists():
        last = json.loads(macro.read_text().splitlines()[-1])
        sectors, tick = last["sectors"], last.get("tick") or tick
    return cat, sectors, tick


def price(sector: dict, extra_supply: float = 0.0) -> float:
    """Sector price after adding our own supply to the world's (confirmed curve)."""
    return sector["base_price_usd"] / (1 + 0.65 * (sector["tick_world_supply"] + extra_supply) / sector["demand_capacity"])


def bus_temp_k(heat_gen_kw: float, heat_reject_kw: float) -> float:
    """Temperature the bus settles at. A radiator sheds its catalog rating only when hot: rejected = rating x (T^4 - sink^4) / 9.19e9."""
    return (SINK_K ** 4 + RADIATOR_K4 * heat_gen_kw / heat_reject_kw) ** 0.25 if heat_reject_kw else float("inf")


def avg_price_to_end(sector_id: str, sector: dict, extra_supply: float, now_tick: int) -> float:
    """Price at the middle of the remaining match: demand capacity keeps growing, so the same supply crowds the market less later."""
    g = CAP_GROWTH.get(sector_id, 0.0)
    mid = now_tick + ticks_left(now_tick) / 2
    grown = sector["demand_capacity"] * (1 + g * mid / END_TICK) / (1 + g * now_tick / END_TICK)
    return price({**sector, "demand_capacity": grown}, extra_supply)


def evaluate(name: str, cat: dict, sectors: dict, now_tick: int) -> dict:
    orbit, sector_id, parts = DESIGNS[name]
    mods = {m["kind"]: m for m in cat["modules"]}
    port = next(s for s in cat["earth_spaceports"] if s["id"] == HOME)
    total = lambda field: sum(mods[k].get(field, 0) * n for k, n in parts.items())
    markup = port["manufacturing_cost_mult"]   # MEASURED one 1.25x; which of manufacturing_cost_mult / earth_import_markup it is cannot be told apart at our port
    build = total("import_cost") * markup
    if sector_id == "orbital_compute":
        units = 4.5 * parts["compute_cluster"]                                                    # PFLOP-ticks per tick
    else:
        units = total("power_gen_kw") / 1000 * HOURS_PER_TICK * COUPLING[orbit] * SUNLIT[orbit]   # MWh per tick, INFERRED
    rev = units * price(sectors[sector_id], units)
    hub = cat["spot_prices_by_hub"][HOME]
    fuel = sum(hub[c] * t for c, t in FUEL_LOAD_T.items()) * 1.07 * 1.06     # ask x ~6% size impact (impact INFERRED)
    left = ticks_left(now_tick)
    rev_avg = units * avg_price_to_end(sector_id, sectors[sector_id], units, now_tick)
    temp = bus_temp_k(total("heat_gen_kw"), total("heat_reject_kw"))
    return {
        "name": name, "mass_t": total("mass_t"), "slots": sum(parts.values()) - 1, "build_usd": build, "fuel_usd": fuel,
        "power_margin_kw": total("power_gen_kw") * SUNLIT[orbit] - total("power_draw_kw"),
        "heat_margin_kw": total("heat_reject_kw") - total("heat_gen_kw"),
        "bus_temp_k": temp, "thermal_ok": temp < MAX_BUS_K.get(sector_id, 345.0),
        "fits_lifter": orbit == "LEO" and total("mass_t") <= LIFTER_LEO_T,
        "units_per_tick": units, "rev_per_tick": rev, "payback_ticks": (build + fuel) / rev,
        "net_by_match_end": rev_avg * left - build - fuel, "delay_cost_per_min": rev * 60 / SECONDS_PER_TICK,
    }


def report() -> str:
    cat, sectors, tick = load()
    left = ticks_left(tick)
    out = [f"Tick {tick} of {MATCH_TICKS}: {left} ticks left, about {left * SECONDS_PER_TICK / 3600:.1f} hours of real time.", ""]
    for sid, s in sectors.items():
        out.append(f"  {sid:22} ${s['clearing_price_usd']:>10,.0f} per {s['unit_label']:11} {s['saturation_ratio']:.0%} of demand capacity used")
    out += ["", f"{'Design':18}{'Mass t':>7}{'Build $':>10}{'Fuel $':>9}{'Rev $/tick':>11}{'Payback':>13}{'Net by match end $':>20}{'Delay $/min':>12}  Checks"]
    for name in DESIGNS:
        r = evaluate(name, cat, sectors, tick)
        checks = [c for ok, c in [(r["power_margin_kw"] >= 0, "power short"), (r["thermal_ok"], f"overheats ({r['bus_temp_k']:.0f} K)"),
                                  (r["fits_lifter"], "not reachable by starter lifter")] if not ok]
        pay = f"{r['payback_ticks']:.0f}t/{r['payback_ticks'] * SECONDS_PER_TICK / 60:.0f}min"
        out.append(f"{name:18}{r['mass_t']:>7.1f}{r['build_usd']:>10,.0f}{r['fuel_usd']:>9,.0f}{r['rev_per_tick']:>11,.0f}{pay:>13}"
                   f"{r['net_by_match_end']:>20,.0f}{r['delay_cost_per_min']:>12,.0f}  {', '.join(checks) or 'ok'}")
    board = DATA / "leaderboard.jsonl"
    if board.exists():
        score = json.loads(board.read_text().splitlines()[-1])["row"]["score"]
        lifter = score.get("fleet_value", 0) / cat["economy"]["company"]["salvage_value_factor"]     # INFERRED
        out += ["", f"Replacing the lifter after an unrecovered launch: about ${lifter:,.0f} (inferred from fleet value / salvage factor).",
                f"Paid for metered state pulls so far: ${score.get('dsn_downlink_cost', 0):,.0f}."]
    out += ["", "Fuel is one full starter load per launch. Revenue assumes full output from the tick after launch and today's",
            "crowding plus our own supply; more teams entering a sector lowers it. Build cost is import cost x 1.25, checked against the lifter rebuild receipt."]
    return "\n".join(out)


if __name__ == "__main__":
    # self-check on the price curve and one design, independent of live data
    s = {"base_price_usd": 620.0, "tick_world_supply": 0.0, "demand_capacity": 90.0}
    assert price(s) == 620.0 and abs(price(s, 90.0) - 620 / 1.65) < 1e-9
    if not (DATA / "catalog.json").exists():
        raise SystemExit("data/catalog.json not found: run the recorder once first.")
    cat, sectors, tick = load()
    r = evaluate("Compute sat, LEO", cat, sectors, tick)
    assert r["fits_lifter"] and r["power_margin_kw"] >= 0 and r["thermal_ok"], r
    print(report())
