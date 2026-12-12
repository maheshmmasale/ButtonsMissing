"""Review-only #32 comparison. Reads recorder files, never submits actions."""

import argparse
import json
import math

from . import payback
from .horizon import ticks_left

CAP = 250_000
INSURANCE = 0.08
FRAME = "frame_orbital"
COMPUTE = (
    ("compute_cluster",) + ("solar_array",) * 3 + ("radiator",) * 2 + ("battery_bank",)
)
POWER = ("solar_power_transmitter",) * 2 + ("radiator",)
DESIGNS = {
    "compute_leo": ("LEO", COMPUTE),
    "power_leo": ("LEO", POWER),
    "single_power_leo": ("LEO", ("solar_power_transmitter", "radiator")),
    "power_geo": ("GEO", POWER),
}
NOMINAL_PFLOPS = 4.5
KBPS_PER_PFLOP = 1200


def compare(cat, sectors, tick, *, earning_ticks, pass_kbps, launch_usd):
    """Earning ticks exclude setup time. Pass rate is sustained effective bandwidth."""
    if not all(
        type(x) in (int, float) and math.isfinite(x) and x >= 0
        for x in (tick, earning_ticks, pass_kbps, launch_usd)
    ):
        raise ValueError("Inputs must be finite and nonnegative")
    horizon = min(earning_ticks, ticks_left(tick))
    modules = {m["kind"]: m for m in cat["modules"]}
    port = next(s for s in cat["earth_spaceports"] if s["id"] == payback.HOME)
    markup = cat["economy"]["company"]["earth_import_markup"]
    cases = {}
    for name, (orbit, parts) in DESIGNS.items():
        items = [modules[k] for k in (FRAME, *parts)]

        def total(field, items=items):
            return sum(m[field] for m in items)

        build = total("import_cost") * port["manufacturing_cost_mult"]
        insured = build * (1 + INSURANCE)
        if "compute_cluster" in parts:
            units = min(NOMINAL_PFLOPS, pass_kbps / KBPS_PER_PFLOP)
            sector = "orbital_compute"
        else:
            units = total("power_gen_kw") / 1000 * cat["meta"]["sim_hours_per_tick"]
            units *= payback.COUPLING[orbit] * payback.SUNLIT[orbit]
            sector = "beamed_energy"
        revenue = units * payback.price(sectors[sector], units)
        outlay = insured + launch_usd
        power = total("power_gen_kw") * payback.SUNLIT[orbit] - total("power_draw_kw")
        heat = total("heat_reject_kw") - total("heat_gen_kw")
        temp = payback.bus_temp_k(total("heat_gen_kw"), total("heat_reject_kw"))
        cases[name] = {
            "mass_t": round(total("mass_t"), 3),
            "average_power_margin_kw": round(power, 2),
            "heat_margin_kw": heat,
            "bus_temp_k": round(temp, 1),
            "thermal_ok": temp < payback.MAX_BUS_K.get(sector, 345.0),
            "fits_starter": orbit == "LEO" and total("mass_t") <= payback.LIFTER_LEO_T,
            "slots_ok": len(parts) <= modules[FRAME]["slot_capacity"],
            "insured_usd": round(insured, 2),
            "stacked_usd": round(insured * markup, 2),
            "within_cap_both": max(insured, insured * markup) <= CAP,
            "gross_usd_per_tick": round(revenue, 2),
            "payback_ticks": math.ceil(outlay / revenue) if revenue else None,
            "net_cash_usd": round(revenue * horizon - outlay, 2),
            "net_cash_price_down_20_usd": round(0.8 * revenue * horizon - outlay, 2),
            "failed_launch_no_payout_usd": -round(outlay, 2),
            "register_draft": {
                "kind": "register_blueprint",
                "name": name,
                "frame": FRAME,
                "modules": list(parts),
            },
        }
    return {
        "tick": tick,
        "earning_ticks": horizon,
        "launch_usd": launch_usd,
        "cases": cases,
    }


def build_draft(blueprint_id, quote_usd):
    """Prepare a separate review after a verified registration receipt. No dispatch."""
    if (
        not isinstance(blueprint_id, str)
        or not blueprint_id.strip()
        or type(quote_usd) not in (int, float)
        or not 0 < quote_usd <= CAP
    ):
        raise ValueError("Require a receipt ID and an insured quote within the kit cap")
    return {
        "kind": "build_assembly",
        "blueprint_id": blueprint_id,
        "node_id": payback.HOME,
        "use_local_fabrication": False,
        "packed": True,
        "insured": True,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--earning-ticks", type=int, required=True)
    parser.add_argument("--pass-kbps", type=float, required=True)
    parser.add_argument(
        "--launch-usd",
        type=float,
        required=True,
        help="All launch costs including fuel, replacement vehicle and any transfer",
    )
    args = parser.parse_args()
    print(json.dumps(compare(*payback.load(), **vars(args)), indent=2))
