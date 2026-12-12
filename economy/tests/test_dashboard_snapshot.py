from economy.dashboard import State


def test_dashboard_missing_rank_and_endgame(tmp_path):
    state = State(tmp_path)
    assert state.snapshot()["headline"]["rank"] is None
    state.pulses.append(dict(tick=9480, cash=3000000, debt=0, rev=0))
    assert state.snapshot()["headline"]["ticks_left"] == 600


def test_depot_is_not_an_additional_stockpile(tmp_path):
    state = State(tmp_path)
    state.boards.append({"row": {"score": {"inventory_value": 20, "depot_inventory_value": 15,
                                          "net_economic_value": 20}}})
    assert state.nev_parts()["parts"]["Other (NEV minus known parts)"] == [0]
