"""A terminal guest can inspect its own foreground HTTP service over IPv4 loopback."""

import os
import re
import socket
import time
from pathlib import Path


def remaining(end):
    left = end - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def sockets(pid, port, peer=None):
    """Match kernel socket IDs, never command lines, process names or server headers."""
    address = f"0100007F:{port:04X}"
    remote = f"0100007F:{peer:04X}" if peer else "00000000:0000"
    state = "01" if peer else "0A"
    matches = []
    with open("/proc/net/tcp") as table:
        for line in table:
            fields = line.split()
            if fields[1:4] == [address, remote, state]:
                matches.append(fields[9])
    if len(matches) == 1 and matches[0] != "0":
        for fd in Path(f"/proc/{pid}/fd").iterdir():
            try:
                if os.readlink(fd) == f"socket:[{matches[0]}]":
                    return matches[0]
            except FileNotFoundError:
                continue
    return None


def read_page(stream, end):
    # Require a complete, connection-delimited response with a matching length.
    raw = bytearray()
    while True:
        stream.settimeout(remaining(end))
        block = stream.recv(4096)
        if not block:
            break
        raw.extend(block)
        if len(raw) > 6144:
            raise ValueError
    head, separator, body = bytes(raw).partition(b"\r\n\r\n")
    if not separator or len(head) > 4092 or len(body) > 2048 or b"\x00" in body:
        raise ValueError
    status, *lines = head.split(b"\r\n")
    if not re.fullmatch(rb"HTTP/1\.[01] 200( [ -~]*)?", status):
        raise ValueError
    headers = {}
    for line in lines:
        name, _, value = line.partition(b":")
        key = name.lower()
        if (
            not re.fullmatch(rb"[a-z0-9-]+", key)
            or not re.fullmatch(rb"[ -~]*", value)
            or b":" not in line
            or key in headers
            or key in (b"transfer-encoding", b"content-encoding", b"upgrade", b"location")
        ):
            raise ValueError
        headers[key] = value.strip().lower()
    if headers.get(b"content-length") != str(len(body)).encode():
        raise ValueError
    if not re.fullmatch(
        rb"text/(plain|html)(; *charset=utf-8)?", headers.get(b"content-type", b"")
    ):
        raise ValueError
    return body.decode("utf-8")


def fetch(child, port, listener, end):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as channel:
        channel.settimeout(remaining(end))
        channel.connect(("127.0.0.1", port))
        peer = channel.getsockname()[1]
        # Wait for accept. A descendant with a different listening or accepted
        # socket must never receive the request.
        while not sockets(child.pid, port, peer):
            time.sleep(min(0.01, remaining(end)))
        if sockets(child.pid, port) != listener or child.poll() is not None:
            raise ValueError
        channel.settimeout(remaining(end))
        channel.sendall(
            f"GET / HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode()
        )
        body = read_page(channel, end)
    if sockets(child.pid, port) != listener or child.poll() is not None:
        raise ValueError
    remaining(end)
    return body


class Previews:
    def __init__(self):
        self.listeners = {}

    def respond(self, child, control, deadline):
        request = control["id"]
        denied = {"id": request, "status": "unavailable"}
        probe = control["action"] == "probe"
        grant = request if probe else control["grant"]
        port = control["port"]
        end = min(deadline, time.monotonic() + 1.5)
        if type(port) is not int or not 1024 <= port <= 65535:
            return denied
        try:
            if probe:
                if grant in self.listeners or len(self.listeners) >= 16:
                    return denied
                self.listeners[grant] = None
                listener = sockets(child.pid, port)
                if listener:
                    fetch(child, port, listener, end)
                    self.listeners[grant] = (port, listener)
                    return {"id": request, "status": "ready"}
            elif self.listeners.get(grant):
                bound, listener = self.listeners[grant]
                if port == bound and sockets(child.pid, port) == listener:
                    text = fetch(child, port, listener, end)
                    return {"id": request, "status": "ok", "text": text}
        except (OSError, ValueError):
            pass
        if grant in self.listeners:
            self.listeners[grant] = None
        return denied
