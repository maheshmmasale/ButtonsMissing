"""Join operator-reviewed simulation evidence with recorder receipts. Never infer a pass."""

import json
import math


def review(store, world, plan):
    if not plan or plan["epoch"] != world.epoch:
        return None
    asm = plan["assembly_id"]
    vehicle = next((a for a in world.assemblies if a.get("assembly_id") == asm), None)
    if not vehicle or vehicle.get("in_transit"):
        return None
    rows = store._fetchall(
        "SELECT seq,payload_json FROM stream_packets WHERE stream_epoch=? AND kind='action_receipt' ORDER BY seq DESC",
        (world.epoch,),
    )
    bindings = {}
    kit_id = plan.get("kit_id")
    kit_receipt = None
    for row in rows:
        d = json.loads(row["payload_json"])
        msg = d.get("summary") or ""
        if (
            d.get("ok") is True
            and kit_id
            and d.get("created_id") == kit_id
            and msg.startswith("built ")
        ):
            kit_receipt = row["seq"]
        if d.get("ok") is not True or msg.split(" to ")[-1].split(" ")[0] != asm:
            continue
        for kind, prefix in (
            ("site", "bound Edge Site Autonomy "),
            ("ascent", "bound Ascent GNC "),
        ):
            if msg.startswith(prefix):
                expected = plan.get(kind + "_id")
                match = bool(expected and f"({expected})" in msg)
                if kind == "ascent" and plan.get("program"):
                    match = f"'{plan['program']}'" in msg and (match or not expected)
                bindings.setdefault(kind, row["seq"] if match else None)
    cost = plan["kit_cost_ceiling_usd"]
    gross = plan["estimated_gross_per_tick"]
    if not (0 < cost < math.inf and 0 < gross < math.inf):
        raise ValueError("Invalid kit estimates")
    checks = {
        "site_bound": bool(bindings.get("site")),
        "bound": bool(bindings.get("ascent")),
        "site_qualified": plan.get("site_qualified") is True,
        "ascent_pass": plan.get("ascent_pass") is True,
        "payload_qualified": plan.get("payload_qualified") is True,
        "kit_confirmed": bool(kit_receipt),
        "program_confirmed": bool(plan.get("program")),
        "cash_floor": world.cash - cost >= plan["reserve_usd"],
    }
    missing = [k for k, v in checks.items() if not v]
    if not missing:
        world.qualified = {**plan, **checks, "set_at_seq": bindings["ascent"]}
    else:
        world.qualified = None
    return {
        "assembly_id": asm,
        "missing": missing,
        "bindings": bindings,
        "kit_receipt": kit_receipt,
        "program": plan.get("program"),
        "payload_program": plan.get("payload_program"),
        "payload_t": plan["payload_t"],
        "fuel_t": vehicle.get("fuel_t"),
        "kit_cost_ceiling_usd": cost,
        "estimated_gross_per_tick": gross,
        "estimated_kit_payback_ticks": math.ceil(cost / gross),
        "sale_verified": plan.get("sale_verified") is True,
    }
