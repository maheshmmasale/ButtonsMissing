"""The one horizon every economy module uses (issue 92): money counts until the match ends, not until 3 PM judging."""
END_TICK = 10_080       # catalog meta.default_match_ticks; tests/test_horizon.py pins it to the catalog fixture


def ticks_left(tick: float, delay: float = 0) -> float:
    """Ticks an asset can still earn if it starts `delay` ticks after `tick`."""
    return max(0, END_TICK - tick - delay)
