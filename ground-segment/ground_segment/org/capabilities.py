"""What each agent can and cannot do today (capabilities.json), plus helpers for the platform build backlog."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

PATH = Path(__file__).with_name("capabilities.json")
_ORDER = {"missing": 0, "partial": 1}


@lru_cache(maxsize=1)
def load() -> dict:
    return json.loads(PATH.read_text())


def for_agent(agent: str) -> list[dict]:
    return list(load().get("agents", {}).get(agent, []))


def missing(agent: str) -> list[dict]:
    """Missing first, then partial; file order is kept inside each group."""
    rows = [c for c in for_agent(agent) if c.get("status") in _ORDER]
    return sorted(rows, key=lambda c: _ORDER[c["status"]])


def summary() -> dict:
    out: dict = {}
    total = {"built": 0, "partial": 0, "missing": 0}
    for agent in load().get("agents", {}):
        counts = {"built": 0, "partial": 0, "missing": 0}
        for c in for_agent(agent):
            if c.get("status") in counts:
                counts[c["status"]] += 1
        out[agent] = counts
        for k, v in counts.items():
            total[k] += v
    out["total"] = total
    return out


def slug(capability: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(capability).lower()).strip("-")[:40].strip("-")
