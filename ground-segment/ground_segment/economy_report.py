"""Read-only #8 report. No direct state pulls, no submitted orders."""

from __future__ import annotations

import argparse
import json
import math
import os
from datetime import datetime, timezone

import httpx
from astrokit.economy import cutoff_today, price_rfp_bid
from astrokit.nev import NEV_ADD_FIELDS, NEV_SUB_FIELDS, nev_from_score

from .log import log_event


def aligned_pulse(packets, epoch, tick):
    return next(
        (
            p["data"]
            for p in packets
            if p["stream_epoch"] == epoch
            and p["tick"] == tick
            and p["data"].get("tick") == tick
        ),
        None,
    )


def reconcile(pulse, board, company_id):
    row = next(
        r for r in board["leaderboard"] if r["score"]["company_id"] == company_id
    )
    score = row["score"]
    required = (*NEV_ADD_FIELDS, *NEV_SUB_FIELDS, "net_economic_value")
    if not all(math.isfinite(score[key]) for key in required):
        raise ValueError("Invalid leaderboard values")
    total, residual = nev_from_score(score)
    matched = pulse["tick"] == board["tick"] and all(
        round(pulse[k], 2) == round(score[k], 2) for k in ("cash", "credit_debt")
    )
    # Telemetry supplies cash and debt. Only the scoreboard reports asset appraisals.
    value = (
        nev_from_score(
            {**score, "cash": pulse["cash"], "credit_debt": pulse["credit_debt"]}
        )[0]
        if matched
        else None
    )
    return {
        "tick": board["tick"],
        "ledger_tick": pulse["tick"],
        "rank": row["rank"],
        "ledger_cash": pulse["cash"],
        "ledger_debt": pulse["credit_debt"],
        "ledger_nev": value,
        "score_components_total": total,
        "server_nev": score["net_economic_value"],
        "residual": residual,
        "dsn_cost": score["dsn_downlink_cost"],
    }


def evaluate(rfp, tick, cost, cash, now):
    def skip(reason):
        return {"rfp_id": rfp["id"], "bid": False, "reason": reason}

    if not rfp["release_tick"] <= tick < rfp["bid_deadline_tick"]:
        return skip("outside bid window")
    if now >= cutoff_today(now):
        return skip("2 PM Pacific spending cutoff")
    if rfp.get("my_bid") is not None:
        return skip("already bid")
    if rfp.get("auction_mode") != "reverse_auction":
        return skip("unsupported auction")
    if not all(
        type(x) in (int, float) and math.isfinite(x) and x > 0
        for x in (rfp["payout"], cost, cash)
    ):
        return skip("missing or invalid financial inputs")
    decision = price_rfp_bid(rfp["id"], rfp["payout"], cost, bond_on="ceiling")
    if decision.bid and cost + decision.bond_escrow > cash:
        return skip("cash below cost plus bond")
    return decision.log_fields()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--costs",
        type=json.loads,
        default={},
        help="JSON object of verified costs by RFP id",
    )
    args = parser.parse_args()
    with (
        httpx.Client(
            base_url=os.environ["GROUND_SEGMENT_URL"],
            headers={"X-Internal-Key": os.environ["INTERNAL_API_KEY"]},
        ) as ledger,
        httpx.Client(
            base_url=os.environ["SPACERACE_API_URL"],
            headers={"Authorization": "Bearer " + os.environ["SPACERACE_API_TOKEN"]},
        ) as market,
    ):
        status = ledger.get("/status").raise_for_status().json()
        if not status["ws_connected"] or not status["healthy"]:
            raise RuntimeError("Ledger offline")
        book = market.get("/v1/market/orderbook").raise_for_status().json()
        rfps = market.get("/v1/rfps").raise_for_status().json()
        board = market.get("/v1/leaderboard").raise_for_status().json()
        pulse = (
            ledger.get("/query/telemetry").raise_for_status().json()["latest_telemetry"]
        )
        aligned = pulse
        if pulse["tick"] != board["tick"]:
            packets = (
                ledger.get(
                    "/query/packets",
                    params={"kind": "telemetry_pulse", "since_tick": board["tick"]},
                )
                .raise_for_status()
                .json()["packets"]
            )
            aligned = (
                aligned_pulse(packets, status["stream_epoch"], board["tick"]) or pulse
            )
    snapshot = reconcile(aligned, board, status["company_id"])
    log_event(
        "economy",
        "snapshot",
        **snapshot,
        book_tick=book["tick"],
        orders=len(book["orders"]),
        recent_trades=len(book["recent_trades"]),
    )
    now = datetime.now(timezone.utc)
    cash = (
        min(pulse["cash"], aligned["cash"])
        if snapshot["ledger_nev"] is not None and abs(snapshot["residual"]) < 0.01
        else None
    )
    for rfp in rfps["rfps"]:
        decision = evaluate(
            rfp,
            max(board["tick"], rfps["tick"], pulse["tick"]),
            args.costs.get(rfp["id"]),
            cash,
            now,
        )
        log_event("economy", "rfp_bid_decision", **decision)


if __name__ == "__main__":
    main()
