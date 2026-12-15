"""Single-window devices. Only registered screen states can cross the broker boundary."""

import json
import socket
import time
from hashlib import sha256
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .workspace import Arguments

POLICY = "dedicated-display-v1"
Label = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
Identity = Annotated[str, Field(pattern=r"^[\w.-]{1,64}$")]
Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Observe(Arguments):
    """Inspect the dedicated application. Returns a reference, visible state and allowed controls."""

    target: Literal["screen"]


class Input(Arguments):
    """Apply one named control to the most recent screen. Copy its reference exactly."""

    reference: str = Field(pattern=r"^[0-9a-f-]{36}$")
    action: Label


TOOLS = {"desktop_observe": Observe, "desktop_input": Input}


class Press(Arguments):
    key: str = Field(pattern=r"^[a-z0-9]$")


class Click(Arguments):
    x: int = Field(ge=0, le=4095)
    y: int = Field(ge=0, le=4095)


class Control(Arguments):
    source: Label
    target: Label
    event: Press | Click


def digest(data):
    return sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Device(Arguments):
    """Installed on the API and workers. Keep the protected socket on device workers only."""

    tenant: Identity
    user: Identity
    requester: Identity
    approver: Identity
    device: Label
    instance: Hash
    application: Label
    window: int = Field(ge=1, le=2**32 - 1)
    revision: Label
    socket: str = Field(pattern=r"^/[a-zA-Z0-9_.\-/]+$", max_length=100)
    screens: dict[Label, Hash] = Field(min_length=1, max_length=32)
    controls: dict[Label, Control] = Field(max_length=32)

    @model_validator(mode="after")
    def valid(self):
        if (
            self.requester == self.approver
            or len(set(self.screens.values())) != len(self.screens)
            or any(
                c.source not in self.screens or c.target not in self.screens or c.source == c.target
                for c in self.controls.values()
            )
        ):
            raise ValueError("Invalid desktop profile")
        return self

    @property
    def binding(self):
        return digest(self.model_dump())

    def scope(self):
        return {
            **self.model_dump(include={"device", "instance", "application", "window", "revision"}),
            "binding": self.binding,
            "classification": "synthetic",
            "policy": POLICY,
        }

    def describe(self, frame):
        state = next(
            (name for name, value in self.screens.items() if value == frame["sha256"]), None
        )
        if not state:
            raise ValueError("Unrecognized screen")
        return {
            "state": state,
            "controls": [name for name, c in sorted(self.controls.items()) if c.source == state],
        }

    def bind(self, call, previous):
        name = call["name"]
        args = TOOLS[name].model_validate(call["args"]).model_dump()
        if call["policy"] != POLICY:
            raise ValueError("Unknown policy")
        result = {**call, "args": args, "display": self.scope(), "version": 1}
        if name == "desktop_input":
            control = self.controls.get(args["action"])
            if (
                not previous
                or args["reference"] != previous["reference"]
                or not control
                or self.describe(previous["after"])["state"] != control.source
            ):
                raise ValueError("Invalid control")
            result.update(
                before=previous["after"],
                control=control.model_dump(),
                expected=self.screens[control.target],
                version=previous["after"]["serial"] + 1,
            )
        return result


class Frame(Arguments):
    window: int = Field(ge=1, le=2**32 - 1)
    serial: int = Field(ge=0, le=2**31 - 1)
    sha256: Hash
    held: bool


class Receipt(Arguments):
    operation: Hash
    instance: Hash
    before: Frame
    after: Frame
    current: Frame


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate field")
    return result


def exchange(device, request, *, lookup):
    """One bounded request on a fresh connection. No automatic retransmission."""
    payload = (
        json.dumps({"method": "lookup" if lookup else "apply", "request": request}).encode() + b"\n"
    )
    deadline = time.monotonic() + 3
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(3)
        conn.connect(device.socket)
        conn.sendall(payload)
        reply = bytearray()
        while len(reply) < 4096 and b"\n" not in reply:
            conn.settimeout(max(0, deadline - time.monotonic()))
            chunk = conn.recv(4096 - len(reply))
            if not chunk:
                break
            reply.extend(chunk)
    if not reply.endswith(b"\n") or reply.count(b"\n") != 1:
        raise ValueError("Missing desktop receipt")
    return json.loads(reply, object_pairs_hook=_object)


def verify(device, request, reply):
    receipt = Receipt.model_validate(reply)
    before, after = receipt.before, receipt.after
    valid = (
        receipt.operation == digest(request)
        and receipt.instance == device.instance
        and all(f.window == device.window and not f.held for f in (before, after))
        and after == receipt.current
    )
    if request["control"] is None:
        valid = valid and before == after
    else:
        valid = (
            valid
            and before.model_dump() == request["before"]
            and after.serial == before.serial + 1
            and after.sha256 == request["expected"]
        )
    if not valid:
        raise ValueError("Device or view changed")
    description = device.describe(after.model_dump())
    reference = request["approval"]
    return {
        "reference": reference,
        **receipt.model_dump(exclude={"current"}),
        "content": json.dumps({"reference": reference, **description}, sort_keys=True),
    }
