"""Point every module at tests/data so the suite passes on a clean checkout (data/ is gitignored)."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from economy import decision, launch_inputs, payback  # noqa: E402

FIXTURES = Path(__file__).parent / "data"


@pytest.fixture(autouse=True)
def hermetic_data(monkeypatch):
    for mod in (payback, launch_inputs, decision):
        monkeypatch.setattr(mod, "DATA", FIXTURES)
