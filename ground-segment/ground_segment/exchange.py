"""ButtonsMissing Exchange: a secondary market on top of Space Race's P2P layer, with a 5% house fee.

Built only from snapshots that market.py already records (listings, rfps.public_utilities,
leaderboard, macro), so it makes ZERO extra calls to the match server and never writes to it.
Anything that would move money is returned as a DRAFT action batch that must go through the gate.

Three settlement modes, chosen by what the game can actually enforce:

  dealer      Physical goods (commodities, propellant, parts) at a node. Both legs are server-escrowed
              P2P `commodity_delivery` contracts: we source at the seller's ask, take custody, then sell to
              the buyer at ask x 1.05. The 5% is enforced by escrow. We only accept the buyer leg once the
              goods are in our custody, so a failed seller never makes us default.
  intro       Software/blueprint licences and services from other teams. Licences must name a program the
              seller owns, so they cannot pass through us: the buyer pays the seller directly and the seller
              pays a 5% introduction fee by P2P contract. Trust-based, enforced only by listing/badge removal.
  rental      Bases for rent (public_utilities: pads, depots, power grids, relays, shipyards). The renter pays the
              base owner directly through buy_depot_fuel / subscribe_power_grid / commission_shipyard_build, so our
              fee is an owner-paid listing fee (intro). Rental of OUR bases is house revenue at 100%.

Player-written text (descriptions, labels) is untrusted: it is length-capped and HTML-escaped, and it never
feeds an agent prompt or a control path.
"""

from __future__ import annotations

import html
import json
import re
from typing import Any

HOUSE_ID = "co-36923"
FEE_BPS = 500
PHYSICAL = {"commodity_supply", "depot_fuel", "haulage", "refining"}
LICENCE = {"software_license"}
TEXT_MAX = 240
_SAFE = re.compile(r"[\x00-\x1f\x7f]")


def clean(text: Any, limit: int = TEXT_MAX) -> str:
    """Untrusted player text: strip control chars and cap length. Escape again at render time."""
    s = _SAFE.sub(" ", str(text or ""))
    return s[:limit] + ("…" if len(s) > limit else "")


def with_fee(amount: float, bps: int = FEE_BPS) -> float:
    return round(float(amount) * (1 + bps / 10_000), 2)


def fee_of(amount: float, bps: int = FEE_BPS) -> float:
    return round(float(amount) * bps / 10_000, 2)


# ---------------------------------------------------------------- trust ----------
def trust_score(score: dict[str, Any]) -> int:
    """0-100 from public leaderboard fields: delivery capability and track record, not size."""
    pts = 30 if score.get("earth_orbit_achieved") else 0
    pts += 40 * max(0.0, min(1.0, float(score.get("reliability_score") or 0)))
    pts += 15 if not score.get("rud_count") else max(0, 15 - 5 * int(score["rud_count"]))
    defaulted = int(score.get("contracts_defaulted") or 0)
    pts += 15 if not defaulted else 0
    pts -= 10 * defaulted
    if float(score.get("penalties") or 0) > 0:
        pts -= 5
    return int(max(0, min(100, round(pts))))


def trust_table(leaderboard_payload: dict | None) -> dict[str, dict[str, Any]]:
    rows = (leaderboard_payload or {}).get("leaderboard") or []
    out = {}
    for r in rows:
        s = r.get("score") or {}
        cid = s.get("company_id")
        if cid:
            out[cid] = {"name": clean(s.get("name"), 40), "rank": r.get("rank"), "trust": trust_score(s),
                        "orbit": bool(s.get("earth_orbit_achieved")), "rud": int(s.get("rud_count") or 0),
                        "defaulted": int(s.get("contracts_defaulted") or 0)}
    return out


# ---------------------------------------------------------------- catalog --------
def _mode(service_kind: str) -> str:
    if service_kind in PHYSICAL:
        return "dealer"
    return "intro"


def listing_offers(listings_payload: dict | None, trust: dict, verified: set[str]) -> list[dict[str, Any]]:
    out = []
    for lst in (listings_payload or {}).get("listings") or []:
        seller = lst.get("company_id", "")
        t = trust.get(seller, {})
        kind = lst.get("service_kind", "")
        price = float(lst.get("unit_price") or 0)
        mode = "house" if seller == HOUSE_ID else _mode(kind)
        out.append({
            "offer_id": f"lst:{lst.get('id')}", "source": "listing", "mode": mode, "kind": kind,
            "seller_id": seller, "seller": t.get("name", seller), "trust": t.get("trust"),
            "verified": seller in verified or seller == HOUSE_ID, "node_id": lst.get("node_id"),
            "unit_price": price, "buyer_price": with_fee(price) if mode == "dealer" else price,
            "house_fee": fee_of(price) if mode in ("dealer", "intro") else price,
            "fee_paid_by": {"dealer": "buyer (in price)", "intro": "seller", "house": "n/a (our product)"}[mode],
            "capacity": lst.get("capacity"), "description": clean(lst.get("description")),
            "listing_id": lst.get("id"), "updated_tick": lst.get("updated_tick"),
        })
    return out


TARIFF_FIELDS = {
    "pad_fee_per_landing": ("landing pad", "per landing"),
    "power_price_per_kwh": ("power grid", "per kWh"),
    "relay_price_per_cmd": ("comms relay", "per command"),
    "shipyard_fee_per_t": ("shipyard berth", "per tonne"),
}


def base_rentals(rfps_payload: dict | None, trust: dict, verified: set[str]) -> list[dict[str, Any]]:
    """Every rentable base the server publishes (rfps.public_utilities), one row per priced service."""
    out = []
    for u in (rfps_payload or {}).get("public_utilities") or []:
        tariff = u.get("tariff") or {}
        if not tariff.get("public_access", False):
            continue
        owner = u.get("company_id", "")
        t = trust.get(owner, {})
        common = {"source": "base", "mode": "house" if owner == HOUSE_ID else "rental",
                  "seller_id": owner, "seller": clean(u.get("company_name") or t.get("name") or owner, 40),
                  "trust": t.get("trust", None if u.get("reliability_score") is None else int(100 * u["reliability_score"])),
                  "verified": owner in verified or owner == HOUSE_ID, "node_id": u.get("node_id"),
                  "base": clean(u.get("label"), 40), "assembly_id": u.get("assembly_id"),
                  "fee_paid_by": "owner (listing fee)" if owner != HOUSE_ID else "n/a (our base)"}
        for field, (what, unit) in TARIFF_FIELDS.items():
            price = tariff.get(field)
            if price is not None and float(price) > 0:
                out.append(dict(common, offer_id=f"base:{u.get('assembly_id')}:{field}", kind=what,
                                unit_price=float(price), unit=unit, buyer_price=float(price),
                                house_fee=fee_of(float(price)), how_to_rent=rental_action(what, u, float(price))))
        for commodity, price in (tariff.get("depot_price_per_t") or {}).items():
            if price:
                out.append(dict(common, offer_id=f"base:{u.get('assembly_id')}:depot:{commodity}",
                                kind=f"fuel depot ({commodity})", unit_price=float(price), unit="per tonne",
                                buyer_price=float(price), house_fee=fee_of(float(price)),
                                how_to_rent=rental_action("fuel depot", u, float(price), commodity)))
    return out


def rental_action(what: str, base: dict, price: float, commodity: str | None = None) -> dict[str, Any]:
    """Draft action a renter sends (to the owner's base, not to us). Placeholders in <angle brackets>."""
    aid, node = base.get("assembly_id"), base.get("node_id")
    if what == "fuel depot":
        return {"kind": "buy_depot_fuel", "spacecraft_id": "<your assembly at " + str(node) + ">",
                "depot_assembly_id": aid, "propellant": {commodity: "<tonnes>"}, "max_unit_price": price}
    if what == "power grid":
        return {"kind": "subscribe_power_grid", "target_node": node, "provider_assembly_id": aid,
                "max_kw": "<kW>", "max_price_per_kwh": price}
    if what == "shipyard berth":
        return {"kind": "commission_shipyard_build", "shipyard_assembly_id": aid,
                "blueprint_id": "<your blueprint>", "max_fee_per_t": price}
    return {"kind": "set_peering_policy", "max_auto_relay_fee": price if what == "comms relay" else 0,
            "max_auto_pad_fee": price if what == "landing pad" else 0}


def house_offers(store) -> list[dict[str, Any]]:
    """Our own products (equatorial pad, transfer plans, ...), set by an operator via POST /exchange/house."""
    entry = store.get_cache("exchange_house_offers")
    items = (entry or {}).get("data") or []
    out = []
    for i, o in enumerate(items):
        if o.get("active", True) is False:  # staged product, not yet sellable (e.g. blueprint not registered)
            continue
        price = float(o.get("unit_price", 0))
        out.append({"offer_id": f"house:{i}", "source": "house", "mode": "house", "kind": clean(o.get("kind"), 40),
                    "seller_id": HOUSE_ID, "seller": "ButtonsMissing", "trust": None, "verified": True,
                    "node_id": o.get("node_id"), "unit_price": price, "buyer_price": price, "house_fee": price,
                    "fee_paid_by": "n/a (our product)", "description": clean(o.get("description")),
                    "evidence": clean(o.get("evidence"), 400),
                    "how_to_buy": {"kind": "propose_p2p_contract", "counterparty_id": HOUSE_ID,
                                   "terms": o.get("terms") or "<see description>", "payment": price,
                                   "duration_ticks": int(o.get("duration_ticks", 60))}})
    return out


def build_exchange(store, tick: int | None = None) -> dict[str, Any]:
    def latest(source: str) -> tuple[dict | None, int | None]:
        rows = store.market_history(source)
        return (rows[0]["payload"], rows[0]["tick"]) if rows else (None, None)

    board, board_tick = latest("leaderboard")
    listings, listings_tick = latest("listings")
    rfps, rfps_tick = latest("rfps")
    trust = trust_table(board)
    verified = set(((store.get_cache("exchange_verified_sellers") or {}).get("data")) or [])
    offers = house_offers(store) + listing_offers(listings, trust, verified) + base_rentals(rfps, trust, verified)
    kinds: dict[str, dict[str, Any]] = {}
    for o in offers:
        k = kinds.setdefault(o["kind"], {"offers": 0, "min": None, "max": None})
        k["offers"] += 1
        p = o["unit_price"]
        k["min"] = p if k["min"] is None else min(k["min"], p)
        k["max"] = p if k["max"] is None else max(k["max"], p)
    return {
        "exchange": "ButtonsMissing Exchange", "house_id": HOUSE_ID, "fee_bps": FEE_BPS,
        "as_of": {"leaderboard": board_tick, "listings": listings_tick, "rfps": rfps_tick, "tick": tick},
        "modes": {"dealer": "escrowed two-leg trade for physical goods; buyer pays ask + 5%",
                  "intro": "seller pays 5% introduction fee on licences/services",
                  "rental": "rent a base directly from its owner; owner pays 5% listing fee",
                  "house": "our own products and bases"},
        "counts": {"offers": len(offers), "bases": sum(o["source"] == "base" for o in offers),
                   "sellers": len({o["seller_id"] for o in offers})},
        "by_kind": dict(sorted(kinds.items(), key=lambda kv: -kv[1]["offers"])),
        "offers": sorted(offers, key=lambda o: (o["mode"] != "house", -(o["trust"] or 0), o["unit_price"])),
    }


# ---------------------------------------------------------------- dealer quote ---
def dealer_quote(seller_id: str, node_id: str, commodity: str, quantity: float, seller_unit_price: float,
                 buyer_id: str = "<buyer company id>", duration_ticks: int = 60) -> dict[str, Any]:
    """Two escrowed legs for a physical-goods trade. DRAFTS ONLY: they must pass the gate.

    ASSUMPTION (verify on the first live trade): in a `commodity_delivery` contract the proposer pays into
    escrow and the counterparty delivers `quantity` at `node_id`; settlement releases the payment.
    """
    if quantity <= 0 or seller_unit_price <= 0:
        raise ValueError("quantity and price must be positive")
    if seller_id == HOUSE_ID:
        raise ValueError("house goods use a house offer, not a dealer trade")
    cost = round(seller_unit_price * quantity, 2)
    price = with_fee(cost)
    terms = {"kind": "commodity_delivery", "node_id": node_id, "commodity": commodity, "quantity": quantity}
    return {
        "mode": "dealer", "fee_bps": FEE_BPS, "seller_cost": cost, "buyer_price": price, "house_margin": round(price - cost, 2),
        "leg1_source_from_seller": {"by": HOUSE_ID, "actions": [
            {"kind": "propose_p2p_contract", "counterparty_id": seller_id, "terms": terms,
             "payment": cost, "duration_ticks": duration_ticks}]},
        "leg2_buyer_proposes_to_us": {"by": buyer_id, "actions": [
            {"kind": "propose_p2p_contract", "counterparty_id": HOUSE_ID, "terms": terms,
             "payment": price, "duration_ticks": duration_ticks}]},
        "leg3_we_accept_after_custody": {"by": HOUSE_ID, "precondition":
            f"our inventory of {commodity} at {node_id} >= {quantity} (leg 1 settled)",
            "actions": [{"kind": "accept_p2p_contract", "contract_id": "<buyer's contract id>"}]},
        "risk_rule": "Never accept leg 2 before leg 1 settles: we only sell what we already hold.",
    }


# ---------------------------------------------------------------- HTML -----------
def render_exchange_html(x: dict[str, Any]) -> str:
    e = html.escape

    def money(v):
        return "" if v is None else f"${v:,.2f}" if v < 100 else f"${v:,.0f}"

    rows = []
    for o in x["offers"]:
        badge = "✔" if o["verified"] else ""
        trust = "" if o["trust"] is None else f"{o['trust']}"
        unit = o.get("unit") or ""
        rows.append(
            f"<tr class='{e(o['mode'])}'><td>{e(o['mode'])}</td><td>{e(str(o['kind']))}</td>"
            f"<td>{e(str(o['seller']))} {badge}</td><td class=n>{e(trust)}</td><td>{e(str(o.get('node_id') or ''))}</td>"
            f"<td class=n>{e(money(o['unit_price']))} {e(unit)}</td><td class=n>{e(money(o['buyer_price']))}</td>"
            f"<td class=n>{e(money(o['house_fee']))}</td><td>{e(o['fee_paid_by'])}</td>"
            f"<td class=d>{e(o.get('description') or o.get('base') or '')}</td></tr>")
    kinds = "".join(f"<li>{e(k)}: {v['offers']} offers, {e(money(v['min']))}–{e(money(v['max']))}</li>"
                    for k, v in list(x["by_kind"].items())[:10])
    modes = "".join(f"<li><b>{e(k)}</b>: {e(v)}</li>" for k, v in x["modes"].items())
    c = x["counts"]
    return f"""<!doctype html><html><head><meta charset=utf-8><title>ButtonsMissing Exchange</title>
<style>body{{font:14px system-ui;background:#07090e;color:#e8ecf4;margin:24px}}h1{{font-size:20px}}
table{{border-collapse:collapse;width:100%}}td,th{{border-bottom:1px solid #1f273a;padding:6px;text-align:left;vertical-align:top}}
.n{{text-align:right;white-space:nowrap}}.d{{color:#8c96ab;font-size:12px;max-width:380px}}tr.house td{{background:#13241a}}
.box{{display:flex;gap:32px}}ul{{margin:4px 0 16px}}a{{color:#60a5fa}}</style></head><body>
<h1>ButtonsMissing Exchange: buy, sell and rent in the Space Race</h1>
<p>{c['offers']} offers · {c['bases']} rentable bases · {c['sellers']} sellers · house fee {x['fee_bps']/100:.0f}% ·
data as of tick {e(str(x['as_of']['listings']))} · <a href="/exchange.json">JSON for agents</a> · <a href="/exchange/quote?help=1">dealer quote API</a></p>
<div class=box><div><b>How it settles</b><ul>{modes}</ul></div><div><b>Market depth</b><ul>{kinds}</ul></div></div>
<table><tr><th>mode</th><th>item</th><th>seller</th><th class=n>trust</th><th>node</th><th class=n>unit price</th>
<th class=n>buyer pays</th><th class=n>house fee</th><th>fee paid by</th><th>details (seller text, unverified)</th></tr>
{''.join(rows)}</table>
<p class=d>Trust 0-100 from public leaderboard fields (orbit, reliability, RUDs, defaults). Seller text is shown as-is and is not verified.
To buy from us or trade through the dealer desk, send an in-game propose_p2p_contract to {e(x['house_id'])}.</p></body></html>"""


def to_json(x: dict[str, Any]) -> str:
    return json.dumps(x, default=str)
