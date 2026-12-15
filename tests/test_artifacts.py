"""Reject incomplete or mismatched output before persisting the guest receipt."""

import base64
import struct
import zlib
from hashlib import sha256

from polyagent_runtime.artifacts import MAX_BYTES, extract


def receipt(raw):
    return {
        "status": "exited",
        "code": 0,
        "artifact": {
            "data": base64.b64encode(raw).decode(),
            "bytes": len(raw),
            "sha256": sha256(raw).hexdigest(),
        },
    }


def pixel(data):
    def chunk(key, body):
        return struct.pack(">I", len(body)) + key + body + struct.pack(">I", zlib.crc32(key + body))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(data))
        + chunk(b"IEND", b"")
    )


def test_accept_only_bounded_complete_media():
    png = pixel(b"\0\0\xff\0")
    wav = struct.pack(
        "<4sI8sIHHIIHH4sIh", b"RIFF", 38, b"WAVEfmt ", 16, 1, 1, 8000, 16000, 2, 16, b"data", 2, 0
    )
    for name, raw, kind in [
        ("sample.wav", wav, "audio/wav"),
        ("sample.png", png, "image/png"),
        ("sample.log", "시험\n".encode(), "text/plain"),
        ("sample.txt", b"a" * MAX_BYTES, "text/plain"),
    ]:
        command = receipt(raw)
        assert extract(name, command) == raw
        assert command["artifact"]["format"] == kind and "data" not in command["artifact"]
    for name, raw in [
        ("sample.wav", wav[:-1]),
        ("sample.wav", png),
        ("sample.png", png + b"<html>"),
        ("sample.png", png[:-1]),
        ("sample.png", pixel(b"\x07\0\0\0")),
        ("sample.png", pixel(b"\0" * 900000)),
        ("../file.log", b"log"),
        ("file.log", b"abc\0"),
        ("file.txt", b"a" * (MAX_BYTES + 1)),
        ("file.txt", b"pass" + b"word=" + b"x"),
        ("file.txt", b""),
        ("x.svg", b"<svg/>"),
    ]:
        command = receipt(raw)
        assert extract(name, command) is None
        assert command["status"] == "artifact_error" and "artifact" not in command


def test_incomplete_output_is_never_forwarded():
    for key, value in [("sha256", "0" * 64), ("data", "a"), ("bytes", 100), ("bytes", True)]:
        command = receipt(b"x")
        command["artifact"][key] = value
        assert extract("log.txt", command) is None
        assert "artifact" not in command and command["status"] == "artifact_error"
