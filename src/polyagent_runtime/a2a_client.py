"""Bounded A2A 1.0 HTTP+JSON text profile. The peer cannot choose a destination."""

import re
import time
from copy import deepcopy

import httpx

from .gateway import GatewayError, _events
from .mcp_client import _parse, fingerprint, load_credential


class Invalid(ValueError):
    pass


ACTIVE = {"SUBMITTED", "WORKING"}
FINAL = {"COMPLETED", "FAILED", "REJECTED", "CANCELED"}


def require(valid):
    if not valid:
        raise Invalid("remote_unverified")


def _id(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,127}", value))
    return value


def _parts(items):
    require(type(items) is list and 1 <= len(items) <= 32)
    parts = []
    for part in items:
        require(
            part.keys() <= {"text", "mediaType"}
            and part.get("mediaType", "text/plain") == "text/plain"
        )
        text = part["text"]
        require(isinstance(text, str) and text and "\x00" not in text)
        parts.append(text)
    return "".join(parts)


def _artifact(item):
    require(item.keys() <= {"artifactId", "name", "description", "parts"})
    return _id(item["artifactId"]), _parts(item["parts"])


def _match(view, data):
    require(data["taskId"] == view["task"] and data["contextId"] == view["context"])


def _status(view, item):
    require(item.keys() <= {"state", "message", "timestamp"})
    state = item["state"]
    require(state.startswith("TASK_STATE_"))
    state = state.removeprefix("TASK_STATE_")
    require(state in ACTIVE | FINAL | {"INPUT_REQUIRED"})
    view.update(status=state, message=None)
    if "message" in item:
        msg = item["message"]
        require(msg.keys() <= {"messageId", "role", "taskId", "contextId", "parts"})
        require(msg["role"] == "ROLE_AGENT")
        _match(view, msg)
        view["message"] = {"id": _id(msg["messageId"]), "text": _parts(msg["parts"])}
    if state == "INPUT_REQUIRED":
        require(view["message"] and view["message"]["text"].strip())


def _snapshot(item, old):
    require(item.keys() <= {"id", "contextId", "status", "artifacts", "history"})
    require(not item.get("history"))
    view = {"task": _id(item["id"]), "context": _id(item["contextId"]), "artifacts": {}}
    if old:
        _match(old, {"taskId": view["task"], "contextId": view["context"]})
    _status(view, item["status"])
    for artifact in item.get("artifacts", []):
        name, content = _artifact(artifact)
        require(name not in view["artifacts"])
        view["artifacts"][name] = content
    if old:
        for key, prefix in old["artifacts"].items():
            require(view["artifacts"][key].startswith(prefix))
    return view


def _stream(items, old):
    # Always restart from the server's complete snapshot. No cumulative append
    # across connections and no positional guess when the snapshot is stale.
    require(1 <= len(items) <= 64 and set(items[0]) == {"task"})
    view = _snapshot(items[0]["task"], old)
    closed = set()
    for event in items[1:]:
        require(view["status"] in ACTIVE and len(event) == 1)
        if "artifactUpdate" in event:
            update = event["artifactUpdate"]
            require(update.keys() <= {"contextId", "taskId", "artifact", "append", "lastChunk"})
            _match(view, update)
            name, part = _artifact(update["artifact"])
            require(name not in closed)
            require(update.get("append", False) is (name in view["artifacts"]))
            view["artifacts"][name] = view["artifacts"].get(name, "") + part
            require(type(update.get("lastChunk", False)) is bool)
            if update.get("lastChunk"):
                closed.add(name)
        else:
            update = event["statusUpdate"]
            require(update.keys() <= {"contextId", "taskId", "status"})
            _match(view, update)
            _status(view, update["status"])
    return view


class Client:
    """Each request uses the pinned origin and a separately scoped credential."""

    def __init__(self, alias, peer):
        self.peer = peer
        self.alias = alias
        self.deadline = time.monotonic() + 12

    def _fetch(self, path, *, data=None, streaming=False):
        cred = load_credential("RUNTIME_AGENT_CREDENTIALS", self.alias)
        token = cred.token.get_secret_value()
        require(
            cred.identity == fingerprint([self.alias, self.peer.model_dump()])
            and re.fullmatch(r"[a-zA-Z0-9._~+/-]{32,}={0,2}", token)
        )
        headers = {
            "Authorization": "Bearer " + token,
            "A2A-Version": "1.0",
            "Accept-Encoding": "identity",
            "Accept": "text/event-stream"
            if streaming
            else "application/a2a+json, application/json",
        }
        if data is not None:
            headers["Content-Type"] = "application/a2a+json"
        require(time.monotonic() < self.deadline)
        raw = bytearray()
        with (
            httpx.Client(timeout=3, trust_env=False, follow_redirects=False) as client,
            client.stream(
                "POST" if data is not None else "GET",
                self.peer.endpoint + path,
                headers=headers,
                json=data,
            ) as response,
        ):
            require(
                response.status_code == 200
                and response.headers.get("content-encoding", "identity") == "identity"
            )
            mime = response.headers.get("content-type", "").split(";")[0].strip()
            require(
                mime == "text/event-stream"
                if streaming
                else mime in ("application/json", "application/a2a+json")
            )
            for part in response.iter_raw():
                require(time.monotonic() < self.deadline and len(raw) + len(part) <= 65536)
                raw.extend(part)
        require(token.encode() not in raw)
        if streaming:
            parsed = [_parse(s) for s in _events(raw.decode())]
        else:
            parsed = _parse(raw.decode())
        # Decoding may reassemble an escaped credential. Never persist a reflected secret.
        require(token not in str(parsed))
        return parsed

    def verify(self):
        peer = self.peer
        card = self._fetch(".well-known/agent-card.json")
        require(fingerprint(card) == peer.card)
        require(
            card["capabilities"]["streaming"] is True
            and card["capabilities"]["pushNotifications"] is True
        )
        require(
            card["supportedInterfaces"]
            == [{"url": peer.endpoint, "protocolBinding": "HTTP+JSON", "protocolVersion": "1.0"}]
        )
        require([item["id"] for item in card["skills"]] == [peer.skill])
        require(card["defaultInputModes"] == card["defaultOutputModes"] == ["text/plain"])

    def call(self, action, identity, previous, request=None):
        old = deepcopy(previous)
        if action == "send":
            message = {
                "messageId": request["id"],
                "contextId": fingerprint(["polyagent.remote.v1", identity]),
                "role": "ROLE_USER",
                "parts": [{"text": request["text"]}],
            }
            if old:
                message.update(taskId=old["task"], contextId=old["context"])
            config = {
                "acceptedOutputModes": ["text/plain"],
                "returnImmediately": True,
                "historyLength": 0,
            }
            if not old:
                config["taskPushNotificationConfig"] = {
                    "url": self.peer.callback + "remote/" + identity + "/notice"
                }
            reply = self._fetch("message:send", data={"message": message, "configuration": config})
            require(set(reply) == {"task"})
            view = _snapshot(reply["task"], old)
            require(view["context"] == message["contextId"])
        else:
            path = "tasks/" + _id(old["task"])
            if action == "subscribe":
                partial = _stream(self._fetch(path + ":subscribe", streaming=True), old)
                # Only a separate task read can make a stream terminal.
                view = _snapshot(self._fetch(path + "?historyLength=0"), partial)
                if partial["status"] not in ACTIVE:
                    require(view == partial)
            elif action == "cancel":
                view = _snapshot(self._fetch(path + ":cancel", data={}), old)
                require(view["status"] == "CANCELED")
            else:
                require(action == "get")
                view = _snapshot(self._fetch(path + "?historyLength=0"), old)
        require(len(view["artifacts"]) <= 16 and sum(map(len, view["artifacts"].values())) <= 16384)
        require(not view["message"] or len(view["message"]["text"]) <= 4096)
        return view


def checked(operation):
    try:
        return operation()
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        GatewayError,
        httpx.HTTPError,
        httpx.InvalidURL,
        OSError,
        RecursionError,
    ):
        raise Invalid("remote_unverified") from None


def notice(event, result):
    require(len(event) == 1)
    if "task" in event:
        _snapshot(event["task"], result)
    else:
        require("statusUpdate" in event)
        message = event["statusUpdate"]
        require(message.keys() <= {"taskId", "contextId", "status"})
        _match(result, message)
        _status(deepcopy(result), message["status"])
