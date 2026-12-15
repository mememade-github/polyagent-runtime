"""End-to-end device signatures for channel adapters. The adapter cannot issue approvals."""

import json
from hashlib import sha256
from typing import Literal

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from pydantic import Field

from .authorization import Name, Record
from .storage import _digest, _require


class Message(Record):
    kind: Literal["direct"]
    message: Name
    prompt: str = Field(min_length=1, max_length=4096)
    files: dict[str, str] = Field(default_factory=dict, max_length=128)


class Query(Record):
    message: Name


class Receipt(Query):
    event_id: str = Field(pattern=r"^[a-f0-9-]{36}$")


class Envelope(Record):
    body: Message | Receipt | Query
    signature: str = Field(pattern=r"^[a-f0-9]{128}$")


def signing_bytes(owner, actor, source, body):
    """Sign the typed request including its fixed destination and all attachment bytes."""
    data = ["polyagent.channel.v1", *owner, actor, source.model_dump(), body.model_dump()]
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("ascii")


def handle(store, caller, envelope):
    body = envelope.body
    source = caller.channel
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(source.public_key))
    try:
        key.verify(
            bytes.fromhex(envelope.signature),
            signing_bytes(caller.owner, caller.id, source, body),
        )
    except InvalidSignature:
        _require(False, "role_mismatch")

    reply = {"source": source.model_dump(), "message": body.message}
    request_key = "channel-" + _digest(reply)
    if isinstance(body, Message):
        attachments = {path: sha256(text.encode()).hexdigest() for path, text in body.files.items()}
        run = store.enqueue(
            caller.owner,
            None,
            request_key,
            body.prompt,
            "agent",
            recipient=caller.id,
            initial_files=body.files or None,
            workspace=bool(body.files),
            channel={**reply, "attachments": attachments},
        )
        return {"id": run, "message": body.message, "attachments": attachments}
    return store.channel_delivery(
        caller.owner,
        caller.id,
        request_key,
        reply,
        body.event_id if isinstance(body, Receipt) else None,
    )
