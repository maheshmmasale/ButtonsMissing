from economy.dashboard import State


def test_dashboard_missing_rank_and_endgame(tmp_path):
    state = State(tmp_path)
    assert state.snapshot()["headline"]["rank"] is None
    state.pulses.append(dict(tick=9480, cash=3000000, debt=0, rev=0))
    assert state.snapshot()["headline"]["ticks_left"] == 600
