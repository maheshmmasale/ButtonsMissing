"""Economics engine: NEV identity, spot costs, demand-curve prices, unit economics of orbital assets.

Numbers come from /v1/catalog (spacerace-docs/catalog.json): module import_cost / mass / power, spot prices,
economy (interest 0.00015/tick, insurance 8%/45%), macro demand curves.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

CATALOG = Path(__file__).resolve().parents[2] / "spacerace-docs" / "catalog.json"
BID_ASK = 1.07
AMM_K = {"chem": 0.00026, "heavy": 0.0052}
CHEM = {"lox", "lh2", "lch4", "rp1"}


def load_catalog(path: Path = CATALOG) -> dict:
    return json.loads(path.read_text())


def nev(cash, escrow, active_infra, fleets_kits_boosters_pads, stockpiles, debt, wrecks=0.0) -> float:
    """PHYSICS_SPEC section 6 identity (appraisal 1.10x active infra, 0.05x wrecks)."""
    return cash + escrow + 1.10 * active_infra + 0.05 * wrecks + fleets_kits_boosters_pads + stockpiles - debt


def spot_cost(cat: dict, commodity: str, tonnes: float, spaceport: dict) -> float:
    """Ask = 1.07x mid x continuous exponential AMM impact x regional multiplier. AMM integrated over quantity."""
    mid = cat["spot_prices_earth"][commodity]
    k = AMM_K["chem"] if commodity in CHEM else AMM_K["heavy"]
    mult = spaceport.get("propellant_cost_mult", 1.0) if commodity in CHEM else 1.0
    impact_avg = (math.exp(k * tonnes) - 1.0) / (k * tonnes) if tonnes > 0 else 1.0
    return mid * BID_ASK * impact_avg * mult * tonnes


def export_price(base: float, q_world: float, q_cap: float) -> float:
    return base / (1.0 + 0.65 * q_world / q_cap)


def module_index(cat: dict) -> dict:
    return {m["kind"]: m for m in cat["modules"]}


def station_case(cat: dict, modules: list[str], spaceport: dict, *, revenue_per_tick: float,
                 launch_cost_usd: float, remaining_ticks: int) -> dict:
    """Unit economics of an orbital station kit. Build cost = sum(import_cost) x manufacturing_cost_mult."""
    idx = module_index(cat)
    mass = sum(idx[m]["mass_t"] for m in modules)
    build = sum(idx[m]["import_cost"] for m in modules) * spaceport.get("manufacturing_cost_mult", 1.0)
    gen = sum(idx[m].get("power_gen_kw", 0) for m in modules)
    draw = sum(idx[m].get("power_draw_kw", 0) for m in modules)
    heat = sum(idx[m].get("heat_gen_kw", 0) for m in modules)
    reject = sum(idx[m].get("heat_reject_kw", 0) for m in modules)
    capex = build + launch_cost_usd
    payback = capex / revenue_per_tick if revenue_per_tick > 0 else math.inf
    gross = revenue_per_tick * remaining_ticks
    return {"modules": modules, "mass_t": round(mass, 2), "build_usd": round(build), "capex_usd": round(capex),
            "power_gen_kw": gen, "power_draw_kw": draw, "power_margin_kw": gen - draw,
            "heat_gen_kw": heat, "heat_reject_kw": reject, "thermal_margin_kw": reject - heat,
            "revenue_per_tick": round(revenue_per_tick), "payback_ticks": round(payback, 1),
            "gross_revenue_remaining_usd": round(gross), "nev_appraisal_gain_usd": round(0.10 * build)}


def compute_station(cat: dict, spaceport: dict, remaining_ticks: int, sunlit: float = 0.66) -> dict:
    sec = cat["macro_economy"]["sectors"]["orbital_compute"]
    price = sec["clearing_price_usd"]
    mods = ["frame_orbital", "compute_cluster", "solar_array", "solar_array", "solar_array", "radiator", "battery_bank"]
    rev = 4.5 * price * min(1.0, sunlit + 0.25)  # battery covers part of eclipse; validate on autonomy stand
    return station_case(cat, mods, spaceport, revenue_per_tick=rev, launch_cost_usd=160_000, remaining_ticks=remaining_ticks)


def power_station(cat: dict, spaceport: dict, remaining_ticks: int, coupling: float = 0.62, sunlit: float = 0.66) -> dict:
    sec = cat["macro_economy"]["sectors"]["beamed_energy"]
    idx = module_index(cat)
    mods = ["frame_orbital", "solar_power_transmitter", "solar_power_transmitter", "radiator"]
    kw = 2 * idx["solar_power_transmitter"]["power_gen_kw"]
    mwh_tick = kw * 8.64 / 1000.0 * coupling * sunlit
    return station_case(cat, mods, spaceport, revenue_per_tick=mwh_tick * sec["clearing_price_usd"],
                        launch_cost_usd=160_000, remaining_ticks=remaining_ticks)


def credit_interest(principal: float, ticks: int, per_tick: float = 0.00015, origination: float = 0.02) -> float:
    return principal * origination + principal * per_tick * ticks
