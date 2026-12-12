"""Deterministic accept rule for incoming P2P purchase proposals (Exchange house products).

A buyer calls `propose_p2p_contract` to us with `terms: {kind: software_license, program_id: ...}` and escrows
the payment. This worker reads OUR contracts ($0, `GET /v1/p2p/contracts`, one request per POLL_TICKS) and
decides each new proposal with a fixed policy. No LLM is involved, and nothing is sent directly: an accepted
proposal becomes a keyed directive (`accept_p2p_contract`) that the control loop dispatches through the
single-writer gate, so the kill switch (`gate stop`) holds it.

Modes (cache `exchange_accept_mode`, default "shadow"):
  off     ignore proposals
  shadow  decide and log only (default until the first real proposal shape has been checked)
  live    enqueue the accept directive

Policy (all must hold):
  * we are the counterparty, not the proposer; the proposal is still open
  * terms kind is a licence we sell and the program/blueprint id is in the price book (active house offers)
  * escrowed payment >= list price; finite and positive
  * licences sold for that id < capacity
  * proposer not on the blocklist (cache `exchange_accept_blocklist`)
  * duration_ticks within MAX_DURATION
Any field we cannot parse means reject, with the raw keys logged so the parser can be fixed.
"""

from __future__ import annotations

import asyncio
import math
from typing import Any

from .log import log_event

POLL_TICKS = 4
MAX_DURATION = 1000
OPEN = {"proposed", "pending", "open", "offered", "awaiting_acceptance"}
LICENCE_KINDS = {"software_license": "program_id", "blueprint_license": "blueprint_id"}
DEFAULT_MODE = "shadow"
LOG_KEEP = 100


def _first(d: dict, *keys, default=None):
    for k in keys:
        if isinstance(d, dict) and d.get(k) is not None:
            return d[k]
    return default


def normalize(raw: dict[str, Any]) -> dict[str, Any]:
    """Map the (undocumented) contract shape onto the fields the policy needs."""
    terms = _first(raw, "terms", "p2p_terms", default={}) or {}
    return {
        "id": _first(raw, "contract_id", "id"),
        "proposer": _first(raw, "proposer_id", "proposer", "from_company_id", "buyer_id", "company_id"),
        "counterparty": _first(raw, "counterparty_id", "counterparty", "to_company_id", "seller_id"),
        "status": str(_first(raw, "status", "state", default="")).lower(),
        "payment": _first(raw, "payment", "payment_usd", "escrow_usd", "escrowed", "amount"),
        "duration": _first(raw, "duration_ticks", "duration"),
        "terms": terms if isinstance(terms, dict) else {},
    }


def price_book(store) -> dict[tuple[str, str], dict[str, Any]]:
    """(terms kind, program/blueprint id) -> {price, capacity}, from ACTIVE house offers."""
    entry = store.get_cache("exchange_house_offers")
    book = {}
    for o in (entry or {}).get("data") or []:
        if o.get("active", True) is False:
            continue
        t = o.get("terms") or {}
        kind = t.get("kind")
        field = LICENCE_KINDS.get(kind)
        item = t.get(field) if field else None
        if item and not str(item).startswith("<"):
            book[(kind, str(item))] = {"price": float(o.get("unit_price", 0)), "capacity": int(o.get("capacity", 20))}
    return book


def decide(c: dict[str, Any], us: str, book: dict, sold: dict, blocklist: set[str]) -> tuple[bool, str]:
    if not c["id"] or not c["proposer"] or not c["counterparty"]:
        return False, "unparsed contract (missing id/proposer/counterparty)"
    if c["counterparty"] != us or c["proposer"] == us:
        return False, "not a proposal to us"
    if c["status"] not in OPEN:
        return False, f"status {c['status']!r} not open"
    kind = c["terms"].get("kind")
    field = LICENCE_KINDS.get(kind)
    if not field:
        return False, f"terms kind {kind!r} not sold"
    key = (kind, str(c["terms"].get(field)))
    offer = book.get(key)
    if not offer:
        return False, f"{field} {key[1]!r} not in price book"
    try:
        pay = float(c["payment"])
    except (TypeError, ValueError):
        return False, "payment not numeric"
    if not math.isfinite(pay) or pay <= 0:
        return False, "payment not positive"
    if pay < offer["price"]:
        return False, f"payment {pay:,.0f} < list {offer['price']:,.0f}"
    if sold.get(key, 0) >= offer["capacity"]:
        return False, "capacity sold out"
    if c["proposer"] in blocklist:
        return False, "proposer blocklisted"
    if c["duration"] is not None and not 0 < int(c["duration"]) <= MAX_DURATION:
        return False, f"duration {c['duration']} out of range"
    return True, f"accept {key[1]} at {pay:,.0f}"


def process(store, contracts: list[dict[str, Any]], us: str, tick: int) -> list[dict[str, Any]]:
    """Decide every not-yet-decided proposal; enqueue accepts in live mode. Returns new decisions."""
    from .gate import stopped

    mode = ((store.get_cache("exchange_accept_mode") or {}).get("data")) or DEFAULT_MODE
    if mode == "off":
        return []
    book = price_book(store)
    blocklist = set(((store.get_cache("exchange_accept_blocklist") or {}).get("data")) or [])
    sold = {tuple(k.split("|", 1)): v for k, v in (((store.get_cache("exchange_accept_sold") or {}).get("data")) or {}).items()}
    log = ((store.get_cache("exchange_accept_log") or {}).get("data")) or []
    decided = {d["id"] for d in log}
    new = []
    for raw in contracts:
        c = normalize(raw)
        if not c["id"] or c["id"] in decided:
            continue
        if c["counterparty"] != us:  # our own outgoing proposals, settled contracts, etc.
            continue
        ok, reason = decide(c, us, book, sold, blocklist)
        action = "accept" if ok else "reject"
        if ok and mode == "live":
            if stopped(store):
                continue  # kill switch: decide again after resume
            store.enqueue_directive(idempotency_key=f"bm-accept-{c['id']}",
                                    actions=[{"kind": "accept_p2p_contract", "contract_id": c["id"]}],
                                    step_name="exchange-accept")
            kind = c["terms"]["kind"]
            k = f"{kind}|{c['terms'][LICENCE_KINDS[kind]]}"
            sold_raw = ((store.get_cache("exchange_accept_sold") or {}).get("data")) or {}
            sold_raw[k] = sold_raw.get(k, 0) + 1
            store.set_cache("exchange_accept_sold", sold_raw)
            sold[tuple(k.split("|", 1))] = sold_raw[k]
            action = "accept_enqueued"
        elif ok:
            action = "accept_shadow"
        d = {"id": c["id"], "tick": tick, "mode": mode, "action": action, "reason": reason,
             "proposer": c["proposer"], "terms": c["terms"], "payment": c["payment"],
             "raw_keys": sorted(raw.keys()) if not c["id"] or "unparsed" in reason else None}
        new.append(d)
        log_event("exchange", "proposal_decided", **{k: v for k, v in d.items() if v is not None})
    if new:
        store.set_cache("exchange_accept_log", (log + new)[-LOG_KEEP:])
    return new


async def poll_contracts(store, client, us_fn) -> None:
    """One authenticated $0 GET per POLL_TICKS stream ticks. Never retried in bursts."""
    previous = None
    while True:
        await asyncio.sleep(1)
        try:
            cursor = store.get_cursor()
            tick = cursor["last_tick"]
            slot = tick // POLL_TICKS
            if tick <= 0 or slot == previous:
                continue
            previous = slot
            us = us_fn()
            if not us:
                continue
            data = await client._request_safe("GET", "/v1/p2p/contracts", allow_retry=False)
            contracts = data.get("contracts") if isinstance(data, dict) else None
            if isinstance(contracts, list):
                process(store, contracts, us, tick)
        except Exception as exc:  # noqa: BLE001 - isolate the poller from network/storage failures
            log_event("exchange", "contracts_poll_failed", level="warning", error=type(exc).__name__)
            await asyncio.sleep(5)
