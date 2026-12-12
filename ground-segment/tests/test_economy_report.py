from datetime import datetime, timezone

from astrokit.nev import NEV_ADD_FIELDS, NEV_SUB_FIELDS

from ground_segment.economy_report import evaluate, reconcile


def test_compare_same_tick_only():
    score = dict.fromkeys((*NEV_ADD_FIELDS, *NEV_SUB_FIELDS), 0)
    score.update(
        company_id="ours",
        cash=100,
        fleet_value=25,
        credit_debt=10,
        net_economic_value=115,
        dsn_downlink_cost=4,
        asset_salvage_value=25,
    )
    board = {"tick": 7, "leaderboard": [{"rank": 2, "score": score}]}
    pulse = {"cash": 100, "credit_debt": 10, "tick": 7}
    assert reconcile(pulse, board, "ours")["ledger_nev"] == 115
    assert (
        reconcile(dict(pulse, cash=99.999999999), board, "ours")["ledger_nev"]
        == 115 - 0.000000001
    )
    assert reconcile(dict(pulse, cash=99.99), board, "ours")["ledger_nev"] is None
    assert reconcile(dict(pulse, tick=6), board, "ours")["ledger_nev"] is None
    assert reconcile(dict(pulse, cash=90), board, "ours")["ledger_nev"] is None


def test_price_only_open_funded_unbid_contracts():
    now = datetime(2026, 12, 12, 21, 59, tzinfo=timezone.utc)
    rfp = {
        "id": "a",
        "release_tick": 10,
        "bid_deadline_tick": 20,
        "payout": 1000,
        "auction_mode": "reverse_auction",
    }
    assert evaluate(rfp, 10, 500, 600, now)["ask_payout"] == 600
    for tick in (9, 20, 30):
        assert not evaluate(rfp, tick, 500, 600, now)["bid"]
    for cost in (None, -1, float("nan"), 501, 1000):
        assert not evaluate(rfp, 11, cost, 600, now)["bid"]
    assert not evaluate(dict(rfp, my_bid={}), 11, 500, 600, now)["bid"]
    assert not evaluate(rfp, 11, 500, 600, now.replace(hour=22, minute=0))["bid"]


def test_never_mix_match_epochs():
    from ground_segment.economy_report import aligned_pulse

    packets = [{"stream_epoch": 1, "tick": 10, "data": {"tick": 10, "cash": 100}}]
    assert aligned_pulse(packets, 2, 10) is None
    assert aligned_pulse(packets, 1, 11) is None
    assert aligned_pulse(packets, 1, 10)["cash"] == 100
