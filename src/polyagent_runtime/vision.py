"""Bounded RGB input. Build the PNG locally so a frame cannot select a URL or metadata."""

import base64
import binascii
import struct
import zlib
from hashlib import sha256
from typing import Literal

from pydantic import Field, model_validator

from .authorization import Name, Record


class Frame(Record):
    kind: Literal["image", "screen"]
    message: Name
    stream: Name
    sequence: int = Field(ge=1, lt=2**63)
    timestamp_ms: int = Field(gt=0, lt=2**53)
    expires_ms: int = Field(gt=0, lt=2**53)
    prompt: str = Field(min_length=1, max_length=4096)
    width: int = Field(gt=0, le=256)
    height: int = Field(gt=0, le=256)
    rgb: str = Field(min_length=4, max_length=87384)

    @model_validator(mode="after")
    def validate_frame(self):
        data = self.pixels()
        if not (
            self.timestamp_ms < self.expires_ms
            and len(data) == self.width * self.height * 3
            and base64.b64encode(data).decode() == self.rgb
        ):
            raise ValueError("invalid_frame")
        return self

    def pixels(self):
        return base64.b64decode(self.rgb, validate=True)

    def manifest(self):
        return {
            **self.model_dump(exclude={"message", "prompt", "rgb"}),
            "sha256": sha256(self.pixels()).hexdigest(),
        }


def png_url(manifest, raw):
    width, height = manifest["width"], manifest["height"]
    if len(raw) != width * height * 3 or sha256(raw).hexdigest() != manifest["sha256"]:
        raise ValueError("frame_mismatch")

    def chunk(name, data):
        return (
            struct.pack(">I", len(data))
            + name
            + data
            + struct.pack(">I", binascii.crc32(name + data))
        )

    stride = 3 * width
    scanlines = b"".join(
        b"\0" + raw[start : start + stride] for start in range(0, len(raw), stride)
    )
    payload = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(scanlines))
        + chunk(b"IEND", b"")
    )
    return "data:image/png;base64," + base64.b64encode(payload).decode()


def review_and_send(exchange, frame, display, permitted):
    """On the trusted device, show the exact pending pixels and prompt before signing."""
    snapshot = Frame.model_validate(frame.model_dump())
    if not permitted():
        raise PermissionError("capture_stopped")
    reviewed = display(
        snapshot.kind, snapshot.prompt, snapshot.width, snapshot.height, snapshot.pixels()
    )
    if reviewed is not True or not permitted():
        raise PermissionError("capture_stopped")
    return exchange(snapshot)
