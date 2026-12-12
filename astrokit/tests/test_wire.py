"""Offline tests for astrokit.wire (shared by both ground segments).

    python3 tests/test_wire.py        (pytest also works)
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from astrokit import wire  # noqa: E402


def test_full_state_detection_incl_embedded_query():
    f = wire.is_full_state_request
    assert f("/v1/company/state") and f("/v1/company/state/")
    assert f("/v1/company/telemetry", {"compact": 0})
    assert f("/v1/company/telemetry?compact=0")
    assert f("/v1/company/telemetry?compact=false")
    assert not f("/v1/company/telemetry") and not f("/v1/company/telemetry?compact=1")
    assert not f("/v1/company/whoami")


def test_budget_and_env_parsing():
    b = wire.FullStateBudget(1)
    b.charge("/v1/company/state")
    try:
        b.charge("/v1/company/state")
    except wire.StateBudgetExceeded:
        pass
    else:
        raise AssertionError("not refused")
    assert b.used == 1
    assert wire.parse_max_full_state_calls(None) == 1
    assert wire.parse_max_full_state_calls(" 3 ") == 3
    for bad in ("x", "-1"):
        try:
            wire.parse_max_full_state_calls(bad)
        except ValueError as exc:
            assert wire.FULL_STATE_ENV in str(exc)
        else:
            raise AssertionError(bad)


def test_retry_delay_and_limits():
    assert wire.retry_delay(0) == 0.35 and wire.retry_delay(3) is None
    assert wire.retry_delay(0, "2") == 2.0 and wire.retry_delay(1, "junk") == 0.8
    assert wire.BACKFILL_LIMIT == 1000 and wire.check_stream_limit(500) == 500
    for bad in (0, 1001):
        try:
            wire.check_stream_limit(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def test_actions_and_keys():
    ok = [{"kind": "set_peering_policy"}]
    assert wire.validate_actions(ok) == []
    assert wire.validate_actions([]) and wire.validate_actions([{}])
    assert wire.validate_actions([{"kind": "launch_transit"}] * 5)
    assert wire.validate_actions(ok * 65)
    k = wire.idempotency_key("m" * 100, "s", 5)
    assert len(k) <= 64 and k == wire.idempotency_key("m" * 100, "s", 5)
    assert wire.idempotency_key("m", "s", 1) == "m.s.t1"
    assert wire.check_idempotency_key("m.s.t1") == []
    assert wire.check_idempotency_key("  ") and wire.check_idempotency_key("k" * 65)


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn(); n += 1; print("PASS", name)
    print("all %d passed" % n)
