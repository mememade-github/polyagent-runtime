"""Inside KVM. The child has no access to the guest serial channel."""

import base64
import json
import os
import signal
import socket
import subprocess
import time
import tty

# Two 1024-character streams can each expand sixfold in JSON, plus
# 5464 bytes of Base64 for a 4 KiB artifact and the reply envelope.
MAX_REPLY = 20 * 1024


def compute(nonce, read_control):
    tty.setraw(0)
    supervisor, endpoint = socket.socketpair(type=socket.SOCK_SEQPACKET)
    supervisor.setblocking(False)
    with endpoint:
        child = subprocess.Popen(
            ["/usr/local/bin/python3.11", "-I", "-B", "/cells.py", str(endpoint.fileno())],
            cwd="/work",
            env={"HOME": "/work", "PATH": "/usr/local/bin:/bin", "LANG": "C.UTF-8"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            pass_fds=(endpoint.fileno(),),
            user=10001,
            group=10001,
            extra_groups=[],
            umask=0o077,
            start_new_session=True,
        )
    deadline = time.monotonic() + 90
    pending = ack = None
    while child.poll() is None:
        if time.monotonic() >= deadline:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
            status = "timeout"
            break
        frame = {"pid": child.pid, "ack": ack, "cells": True}
        try:
            raw = supervisor.recv(MAX_REPLY + 1)
        except BlockingIOError:
            raw = None
        if raw:
            if pending is None or len(raw) > MAX_REPLY:
                raise ValueError("Unsolicited or excessive cell response")
            frame["cell"] = {"id": pending, "payload": base64.b64encode(raw).decode("ascii")}
            pending = None
        print(nonce, json.dumps({"terminal": frame}), flush=True)
        ack = None
        control = read_control(deadline)
        if time.monotonic() >= deadline:
            continue
        if control:
            ack = {"id": control["id"], "status": "applied"}
            action = control["action"]
            try:
                if child.poll() is not None:
                    ack["status"] = "closed"
                elif action == "cell" and pending is None:
                    data = json.dumps(
                        {k: control[k] for k in ("text", "file") if k in control}
                    ).encode()
                    if supervisor.send(data) != len(data):
                        raise ValueError("Incomplete cell")
                    pending = control["id"]
                elif action == "interrupt" and pending and control["target"] == pending:
                    os.killpg(child.pid, signal.SIGINT)
                elif action == "close" and pending is None:
                    supervisor.shutdown(socket.SHUT_WR)
                elif action == "stop":
                    os.killpg(child.pid, signal.SIGKILL)
                else:
                    ack["status"] = "refused"
            except OSError:
                ack["status"] = "rejected"
        time.sleep(max(0, min(0.2, deadline - time.monotonic())))
    else:
        status = "exited" if child.returncode >= 0 else "signalled"
    return {
        "pid": child.pid,
        "cells": True,
        "ack": ack,
        "code": child.returncode,
        "status": status,
        "unconfirmed_cell": pending,
    }
