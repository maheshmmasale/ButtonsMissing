# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==1.30.0"]
# ///
"""Exercise every registered tool against an offline GET-only transport."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import swarm_mcp as api


async def test_tools():
    tools = await api.server.list_tools()
    expected = {
        "list_missions": "missions",
        "list_decisions": "decisions",
        "telemetry": "telemetry",
        "action_receipts": "receipts",
        "market": "market",
    }
    assert {t.name for t in tools} == set(expected)
    for t in tools:
        assert t.annotations.readOnlyHint and not t.annotations.destructiveHint
        with (
            patch.object(api, "team_key", return_value="fixture"),
            patch.object(api.httpx, "get") as get,
        ):
            url = api.URL + "/team/" + expected[t.name]
            get.return_value = httpx.Response(
                200, json={"tick": 7}, request=httpx.Request("GET", url)
            )
            result = await api.server.call_tool(t.name, {})
            assert result[1]["tick"] == 7
            assert get.call_count == 1 and get.call_args.args == (url,)
            assert not get.call_args.kwargs["follow_redirects"]
    print("5 tools passed, all read-only GETs")


if __name__ == "__main__":
    asyncio.run(test_tools())
