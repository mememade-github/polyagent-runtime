"""Read the MCP Tasks 2026-07-28 status attached to one approved operation."""

import re
from datetime import datetime, timedelta

from .mcp_client import Unavailable, fingerprint


class Waiting(Exception):
    """A new worker can take the next poll after the committed interval."""


TERMINAL = {"completed", "cancelled", "failed"}


def _require(value):
    if not value:
        raise Unavailable("mcp_task_invalid")


def time(value):
    _require(
        isinstance(value, str)
        and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.][0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})",
            value,
        )
    )
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        raise Unavailable("mcp_task_invalid") from None
    _require(stamp.tzinfo)
    return stamp


def expiry(state):
    if state["ttlMs"] is not None:
        try:
            return time(state["createdAt"]) + timedelta(milliseconds=state["ttlMs"])
        except OverflowError:
            raise Unavailable("mcp_task_invalid") from None


def check(state, now):
    _require(time(state["lastUpdatedAt"]) <= now + timedelta(seconds=30))
    if (end := expiry(state)) and end <= now:
        raise Unavailable("mcp_task_expired")


def _state(result, prior):
    key = result.get("taskId")
    _require(isinstance(key, str) and re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", key))
    status = result.get("status")
    _require(isinstance(status, str) and status in TERMINAL | {"working", "input_required"})
    ttl = result.get("ttlMs")
    interval = result.get("pollIntervalMs", 1000)
    _require("ttlMs" in result and (ttl is None or type(ttl) is int and 0 <= ttl <= 2**53 - 1))
    _require(type(interval) is int and 0 <= interval <= 2**53 - 1)
    created = time(result.get("createdAt"))
    updated = time(result.get("lastUpdatedAt"))
    _require(created <= updated)
    if prior:
        _require(prior["taskId"] == key and time(prior["createdAt"]) == created)
        _require(time(prior["lastUpdatedAt"]) <= updated)
        _require(prior["status"] not in TERMINAL or prior["status"] == status)
    return {
        "taskId": key,
        "status": status,
        "ttlMs": ttl,
        "pollIntervalMs": interval,
        "createdAt": result["createdAt"],
        "lastUpdatedAt": result["lastUpdatedAt"],
    }


def verify(state, prior):
    _require(isinstance(state, dict) and _state(state, prior) == state)


def progress(result, prior=None):
    _require(result.get("resultType") == ("complete" if prior else "task"))
    state = _state(result, prior)
    status = state["status"]
    if prior:
        for kind, field in (
            ("completed", "result"),
            ("failed", "error"),
            ("input_required", "inputRequests"),
        ):
            _require((status == kind) == (field in result))
            if field in result:
                _require(isinstance(result[field], dict))
    else:
        _require(not {"result", "error", "inputRequests"}.intersection(result))
    return state


def prompt(requests, server, call):
    """Admit one input round for the approved tool. Never forward server prose on a mismatch."""
    _require(isinstance(requests, dict) and len(requests) == 1)
    key, request = next(iter(requests.items()))
    _require(re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", key))
    if isinstance(request, dict) and request.get("method") == "sampling/createMessage":
        _require(
            call.get("sampling")
            and set(request) == {"method", "params"}
            and fingerprint(request["params"]) == fingerprint(call["sampling"])
        )
        return {"key": key, "params": {"mode": "sampling", **call["sampling"]}}
    if request in ({"method": "roots/list"}, {"method": "roots/list", "params": {}}):
        _require(call.get("roots"))
        return {"key": key, "params": {"mode": "roots", "roots": call["roots"]}}
    _require(
        call.get("elicitation")
        and isinstance(request, dict)
        and set(request) == {"method", "params"}
        and request["method"] == "elicitation/create"
    )
    params = request["params"]
    _require(isinstance(params, dict))
    params = {"mode": "form", **params}
    _require(
        any(
            p.tool == call["args"]["name"] and fingerprint(p.request()) == fingerprint(params)
            for p in server.elicitation
        )
    )
    return {"key": key, "params": params}


def response(prompt, action, content):
    _require(action in ("accept", "decline", "cancel"))
    params = prompt["params"]
    if params["mode"] == "sampling":
        _require(content is None and action == "accept")
        return {"action": "accept"}
    if params["mode"] == "roots":
        _require(content is None and action == "accept")
        return {"roots": params["roots"]}
    if action != "accept" or params["mode"] == "url":
        _require(content is None)
        return {"action": action}
    fields = params["requestedSchema"]["properties"]
    _require(isinstance(content, dict) and fields.keys() == content.keys())
    _require(all(v in fields[k]["enum"] for k, v in content.items()))
    return {"action": action, "content": content}
