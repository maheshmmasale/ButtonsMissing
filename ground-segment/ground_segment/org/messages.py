"""Typed, size-capped, need-to-know messages: the only way agents exchange information (README: six channels)."""

from __future__ import annotations

import json
import re

from . import charters

MAX_BODY_BYTES = 1024
REPORT_KEYS = {"status", "kpis", "top_risk", "ask"}
_SECRET = re.compile(r"\bsr-[A-Za-z0-9_-]{4,}|sk-ant-|password|api[_-]?key", re.I)


class MessageError(ValueError):
    """The message breaks a sharing rule; nothing was stored."""


def _need(ok, why: str) -> None:
    if not ok:
        raise MessageError(why)


def _interface(provider: str, body: dict, payload: str) -> dict:
    name = body.get("interface")
    spec = charters.serves(provider, name) if isinstance(name, str) else None
    _need(spec is not None, f"{provider} does not serve interface {name!r}")
    _need(set(body) == {"interface", payload} and isinstance(body[payload], dict), f"body must be {{interface, {payload}}}")
    return spec


def validate(type_: str, sender: str, recipient: str, body: dict, refs=()) -> None:
    """Raise MessageError unless the message obeys the envelope, direction and schema rules."""
    known = charters.agents()
    _need(type_ in charters.load()["message_envelope"]["types"], f"unknown message type {type_!r}")
    _need(sender in known or (sender == "pulse" and type_ == "alert"), f"unknown sender {sender!r}")
    _need(recipient in known, f"unknown recipient {recipient!r}")
    _need(isinstance(body, dict), "body must be a dict")
    try:
        text, refs_text = json.dumps(body), json.dumps(list(refs))
    except (TypeError, ValueError) as exc:
        raise MessageError(f"body and refs must be JSON: {exc}") from None
    _need(len(text.encode()) <= MAX_BODY_BYTES, f"body exceeds {MAX_BODY_BYTES} bytes")
    _need(not _SECRET.search(text + refs_text), "body looks like it carries a credential")
    if type_ == "goal":
        _need(charters.boss(recipient) == sender, "goals only go down the reporting line")
        _need({"objective", "kpi"} <= body.keys(), "goal needs objective and kpi")
    elif type_ == "report":
        _need(charters.boss(sender) == recipient, "reports only go up the reporting line")
        _need(body.keys() <= REPORT_KEYS, f"report may only carry {sorted(REPORT_KEYS)}")
    elif type_ == "service_request":
        spec = _interface(recipient, body, "args")
        _need(set(body["args"]) == set(spec["in"]), f"args must be exactly {spec['in']}")
    elif type_ == "service_response":
        spec = _interface(sender, body, "result")
        _need(set(body["result"]) <= set(spec["out"]), f"result may only carry {spec['out']}")
    elif type_ == "decision_memo":
        _need(isinstance(body.get("approvers"), list) and recipient in body["approvers"], "decision memos go to approvers only")
        _need({"delta_nev", "cost_usd"} <= body.keys(), "decision memo needs delta_nev and cost_usd")
    elif type_ == "alert":
        _need({"severity", "summary"} <= body.keys(), "alert needs severity and summary")


def send(org, type_: str, sender: str, recipient: str, tick: int, body: dict, refs=(), ttl_ticks: int = 120) -> str:
    """Validate, then store. Returns the msg_id."""
    validate(type_, sender, recipient, body, refs)
    _need(ttl_ticks > 0, "ttl_ticks must be positive")
    return org.post_message(type_, sender, recipient, tick, tick + ttl_ticks, body, list(refs))


def inbox(org, agent: str, tick: int, types=()) -> list[dict]:
    """Live messages addressed to `agent` only (expires_tick > tick), newest first."""
    _need(agent in charters.agents(), f"unknown agent {agent!r}")
    return [m for m in org.messages(recipient=agent, types=tuple(types), limit=500) if m["expires_tick"] > tick]


def request_service(org, handlers: dict, sender: str, provider: str, interface: str, args: dict, tick: int) -> dict:
    """Ask a published interface; the answer is cut down to its declared "out" fields before anyone sees it."""
    req = send(org, "service_request", sender, provider, tick, {"interface": interface, "args": args})  # checks serves + "in"
    out = charters.serves(provider, interface)["out"]
    handler = (handlers or {}).get((provider, interface))
    raw = handler(args) if handler else {}
    result = {k: raw[k] for k in out if k in raw} if isinstance(raw, dict) else {}
    send(org, "service_response", provider, sender, tick, {"interface": interface, "result": result}, refs=[req])
    return result
