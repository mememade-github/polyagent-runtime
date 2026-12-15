"""One unprivileged Python process. Treat every reply as user-controlled data."""

import base64
import contextlib
import json
import os
import resource
import socket
import stat
import sys


class Capture:
    def __init__(self):
        self.text = ""
        self.truncated = False

    def write(self, value):
        space = 1024 - len(self.text)
        self.text += value[:space].replace("\x00", "�")
        self.truncated |= len(value) > space
        return len(value)

    def flush(self):
        pass


def collect(name):
    fd = os.open("/work/" + name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError()
        raw = handle.read(4097)
        if not 0 < len(raw) <= 4096:
            raise ValueError()
        return base64.b64encode(raw).decode("ascii")


def run(namespace, job):
    out, err = Capture(), Capture()
    reply = {"status": "returned"}
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = compile(job["text"], "<cell>", "exec", dont_inherit=True)
            exec(code, namespace)  # noqa: S102 -- the unprivileged KVM interpreter only
        if "file" in job:
            try:
                reply["data"] = collect(job["file"])
            except (OSError, ValueError):
                reply["status"] = "artifact_error"
    except KeyboardInterrupt:
        reply["status"] = "interrupted"
    except MemoryError:
        reply["status"] = "memory_error"
    except BaseException as exc:  # noqa: BLE001 -- capture cell errors including SystemExit
        reply.update(status="error", error=type(exc).__name__[:64])
    return {
        **reply,
        "stdout": out.text,
        "stderr": err.text,
        "truncated": out.truncated or err.truncated,
    }


if __name__ == "__main__":
    # No other thread or process under this guest UID can outlive a cell.
    resource.setrlimit(resource.RLIMIT_NPROC, (1, 1))
    channel = socket.socket(fileno=int(sys.argv[1]))
    namespace = {"__name__": "__main__"}
    while data := channel.recv(4096):
        result = run(namespace, json.loads(data))
        channel.sendall(json.dumps(result, ensure_ascii=False).encode("utf-8", "replace"))
