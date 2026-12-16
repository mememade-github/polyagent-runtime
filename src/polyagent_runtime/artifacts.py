"""Retain only selected build output, separate from the model's durable history."""

import base64
import re
import struct
import zlib
from hashlib import sha256
from typing import Literal
from uuid import uuid4

from pydantic import Field

from . import workspace as ws

NAME = re.compile(r"[A-Za-z0-9_-]{1,64}\.(txt|log|png|wav)")
OWNER_BYTES = 1 << 20
MAX_BYTES = 48 << 10


class Retirement(ws.Arguments):
    scope: str = Field(pattern=r"^(owner|[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12})$")
    name: str = Field(pattern="^" + NAME.pattern + "$")
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")


class Grant(ws.Arguments):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    classification: Literal["synthetic"]
    viewer: str = Field(pattern=r"^[\w.-]{1,64}$")
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    seconds: int = Field(ge=1, le=3600)


def _png(raw):
    # Deliberately small subset. No metadata, palettes, interlacing or trailing bytes.
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return False
    pos = 8

    def chunk(expected):
        nonlocal pos
        if len(raw) < pos + 12:
            raise ValueError()
        size = int.from_bytes(raw[pos : pos + 4], "big")
        end = pos + 8 + size
        if (
            raw[pos + 4 : pos + 8] != expected
            or end + 4 > len(raw)
            or zlib.crc32(raw[pos + 4 : end]) != int.from_bytes(raw[end : end + 4], "big")
        ):
            raise ValueError()
        data = raw[pos + 8 : end]
        pos = end + 4
        return data

    header = chunk(b"IHDR")
    if len(header) != 13 or header[8:] not in (b"\x08\x02\0\0\0", b"\x08\x06\0\0\0"):
        return False
    w, h = struct.unpack(">II", header[:8])
    if not (1 <= w <= 256 and 1 <= h <= 256):
        return False
    stride = 1 + w * (3 if header[9] == 2 else 4)
    stream = zlib.decompressobj()
    pixels = stream.decompress(chunk(b"IDAT"), stride * h + 1)
    return (
        len(pixels) == stride * h
        and stream.eof
        and not stream.unused_data
        and all(t <= 4 for t in pixels[::stride])
        and not chunk(b"IEND")
        and pos == len(raw)
    )


def _wave(raw):
    if len(raw) <= 44:
        return False
    riff, total, wave, size, fmt, channels, hz, rate, align, bits, tag, length = struct.unpack(
        "<4sI8sIHHIIHH4sI", raw[:44]
    )
    return (
        riff == b"RIFF"
        and total == len(raw) - 8
        and wave == b"WAVEfmt "
        and size == 16
        and fmt == channels == 1
        and hz in (8000, 16000, 24000, 44100, 48000)
        and bits == 16
        and rate == hz * 2
        and align == 2
        and tag == b"data"
        and length == len(raw) - 44
        and length % 2 == 0
    )


def _type(name, raw):
    extension = NAME.fullmatch(name)
    if not extension:
        raise ValueError()
    if extension[1] in ("txt", "log"):
        text = raw.decode("utf-8")
        if not ws.SECRET.search(text) and all(ch.isprintable() or ch in "\r\n\t" for ch in text):
            return "text/plain"
    elif extension[1] == "png" and _png(raw):
        return "image/png"
    elif extension[1] == "wav" and _wave(raw):
        return "audio/wav"
    raise ValueError()


def extract(name, command):
    """Strip bytes before producing any receipt, even for a rejected response."""
    item = command.pop("artifact", None)
    stdout = command.pop("stdout", None)
    command.pop("stderr", None)
    if stdout:
        command["export_stdout_sha256"] = sha256(stdout.encode()).hexdigest()
    if (
        command.get("status") != "exited"
        or type(command.get("code")) is not int
        or command["code"] != 0
    ):
        return None
    try:
        ref, raw = unpack(name, item)
    except ValueError:
        command.update(status="artifact_error", reason="invalid_output")
        return None
    command["artifact"] = ref
    return raw


def unpack(name, item):
    """Verify a single complete transfer before assigning a private reference."""
    try:
        encoded = item["data"]
        if not isinstance(encoded, str) or len(encoded) > 65536:
            raise ValueError()
        raw = base64.b64decode(encoded, validate=True)
        digest = sha256(raw).hexdigest()
        if (
            type(item["bytes"]) is not int
            or not 0 < len(raw) <= MAX_BYTES
            or len(raw) != item["bytes"]
            or digest != item["sha256"]
        ):
            raise ValueError()
        kind = _type(name, raw)
    except (ValueError, TypeError, KeyError, zlib.error):
        raise ValueError("invalid_output") from None
    ref = {
        "id": str(uuid4()),
        "name": name,
        "format": kind,
        "bytes": len(raw),
        "sha256": digest,
    }
    return ref, raw
