"""Most swarm tests use toy dollar amounts, so the $400k reserve floor is off unless a test sets it."""
import pytest


@pytest.fixture(autouse=True)
def no_reserve_floor(monkeypatch):
    monkeypatch.setenv("SWARM_RESERVE_USD", "0")
