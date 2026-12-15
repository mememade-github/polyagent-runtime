"""Trusted local device adapter. Send reviewed text and metadata only."""

from hashlib import sha256
from time import time_ns
from typing import Literal

from pydantic import Field

from .authorization import Name, Record

RATE = 16000
BLOCK = RATE // 10
MAX_SAMPLES = RATE * 60


class Listen(Record):
    kind: Literal["listen"] = "listen"


class Caption(Record):
    kind: Literal["caption"] = "caption"
    message: Name
    stream: Name
    sequence: int = Field(ge=1, lt=2**63)
    policy: int = Field(ge=1, lt=2**63)
    timestamp_ms: int = Field(gt=0, lt=2**53)
    expires_ms: int = Field(gt=0, lt=2**53)
    encoding: Literal["pcm_s16le_16000_mono"] = "pcm_s16le_16000_mono"
    samples: int = Field(gt=0, le=MAX_SAMPLES)
    digest: str = Field(pattern="^[0-9a-f]{64}$")
    text: str = Field(min_length=1, max_length=4096)


class PendingCaption:
    """Keep retries bound to the same local consent and signed exchange."""

    def __init__(self, caption, check, exchange):
        self.message = caption.message
        self._caption = caption
        self._check = check
        self._exchange = exchange

    def discard(self):
        self._caption = None

    def submit(self):
        try:
            if self._caption is None or self._check() != self._caption.policy:
                raise PermissionError("capture_stopped")
            return self._exchange(self._caption)
        except PermissionError:
            self.discard()
            raise


class Playback(Record):
    kind: Literal["inspect", "discard", "start", "progress", "interrupted", "complete"]
    message: Name
    event_id: str = Field(pattern="^[a-f0-9-]{36}$")
    generated: int = Field(default=0, ge=0, le=MAX_SAMPLES)
    played: int = Field(default=0, ge=0, le=MAX_SAMPLES)
    digest: str = Field(default="", pattern="^(?:[0-9a-f]{64})?$")


def capture(exchange, message, stream, sequence, expires_ms, read, review, permitted):
    """Read signed 16-bit mono PCM locally. The operator reviews the caption before submission."""

    def check():
        if not permitted() or time_ns() // 1000000 >= expires_ms:
            raise PermissionError("capture_stopped")
        version = exchange(Listen())["policy"]
        if not permitted() or time_ns() // 1000000 >= expires_ms:
            raise PermissionError("capture_stopped")
        return version

    version = check()
    start = time_ns() // 1000000
    raw = bytearray()
    try:
        while True:
            if check() != version:
                raise PermissionError("capture_stopped")
            block = read(BLOCK)
            if type(block) is not bytes or len(block) % 2 or len(block) > 2 * BLOCK:
                raise ValueError("bad_pcm")
            if not block:
                break
            if len(raw) + len(block) > MAX_SAMPLES * 2:
                raise ValueError("recording_too_long")
            raw.extend(block)
        if not raw:
            raise ValueError("empty_recording")
        if check() != version:
            raise PermissionError("capture_stopped")
        digest = sha256(raw).hexdigest()
        text = review(memoryview(raw).toreadonly(), RATE)
        if not text or check() != version:
            raise PermissionError("capture_stopped")
        caption = Caption(
            message=message,
            stream=stream,
            sequence=sequence,
            policy=version,
            timestamp_ms=start,
            expires_ms=expires_ms,
            samples=len(raw) // 2,
            digest=digest,
            text=text,
        )
        return PendingCaption(caption, check, exchange)
    finally:
        raw[:] = b"\x00" * len(raw)


def play(exchange, reply, render, output, stopped):
    """Render locally. Output returns the number of played samples, never an enqueue count."""

    def report(kind, **values):
        return exchange(
            Playback(kind=kind, message=reply["message"], event_id=reply["event_id"], **values)
        )

    current = report("inspect")
    if current["status"] != "ready":
        return current
    if stopped():
        return report("discard")
    if current["answer"] != sha256(reply["result"].encode()).hexdigest():
        raise ValueError("wrong_answer")
    pcm = render(reply["result"], RATE)
    if type(pcm) is not bytes or not 0 < len(pcm) <= 2 * MAX_SAMPLES or len(pcm) % 2:
        raise ValueError("bad_pcm")
    total = len(pcm) // 2
    attrs = {"generated": total, "digest": sha256(pcm).hexdigest()}
    claim = report("start", **attrs)
    offset = 0
    while offset < total:
        if stopped():
            return report("interrupted", played=offset, **attrs)
        chunk = pcm[offset * 2 : (offset + BLOCK) * 2]
        count = output(chunk, stopped)
        if type(count) is not int or not 0 <= count <= len(chunk) // 2:
            raise ValueError("invalid_played_count")
        offset += count
        if count * 2 != len(chunk) or (offset < total and stopped()):
            return report("interrupted", played=offset, **attrs)
        claim = report("complete" if offset == total else "progress", played=offset, **attrs)
    return claim
