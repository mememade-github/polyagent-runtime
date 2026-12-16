"""Entrypoint for the disconnected Compose stack, including ordinary restarts."""

import hashlib
import os
import secrets
import sys
from pathlib import Path

from polyagent_runtime import authorization
from polyagent_runtime.cli import route
from polyagent_runtime.executor import Executor, _docker
from polyagent_runtime.storage import Store

# This fixed probe is part of commissioning. It never consumes a submitted job.
PROBE = """
import os, socket, sys
from pathlib import Path
if os.getuid() != 10001 or socket.if_nameindex() != [(1, "lo")]: sys.exit(1)
if {"DATABASE_URL", "PGPASSWORD", "RUNTIME_GATEWAY_KEY"}.intersection(os.environ): sys.exit(2)
for name in ("/var/run/docker.sock", "/offline_guard.py", "/dev/kvm", "/opt/runtime"):
    if Path(name).exists(): sys.exit(3)
print(sys.argv[1])
"""


def check_launcher():
    image = os.environ["RUNTIME_KVM_IMAGE"]
    with open("/usr/bin/docker", "rb") as binary:
        if hashlib.file_digest(binary, "sha256").hexdigest() != os.environ["RUNTIME_COLD_CLI"]:
            raise SystemExit("Unexpected Docker CLI")
    images = _docker(
        "image", "ls", "--no-trunc", "-a", "--format", "{{.Repository}}:{{.Tag}} {{.ID}}"
    ).splitlines()
    if sorted(images) != os.environ["RUNTIME_COLD_IMAGES"].splitlines() or not any(
        line.endswith(" " + image) for line in images
    ):
        raise SystemExit("Unexpected offline images")
    executor = Executor(image, int(os.environ["RUNTIME_KVM_GID"]))
    nonce = secrets.token_hex(16)
    result = executor.run({"probe.py": PROBE}, ["python", "probe.py", nonce])
    if (result["status"], result.get("code"), result.get("stdout")) != ("exited", 0, nonce + "\n"):
        raise SystemExit("Offline command probe failed")
    if os.environ.get("RUNTIME_KVM_BROWSER") == "1":
        files = {"index.html": f"<h1>{nonce}</h1>"}
        job = {
            "files": list(files),
            "tabs": list(files),
            "tab": 0,
            "visit": "",
            "back": False,
            "frame": "",
        }
        reply = executor.run(files, None, browser=job)
        if reply["status"] != "observed" or nonce not in reply["observation"]["aria"]:
            raise SystemExit("Offline browser probe failed")


def main():
    role = {"serve": "api", "work": "worker"}[sys.argv[1]]
    store = Store(os.environ["DATABASE_URL"])
    mode, gateway = route()
    # Refuse ungoverned startup even on a newly initialized database.
    with store._transaction(role) as db:
        _, rules = authorization.current(db)
        if (
            mode != "agent"
            or not rules
            or rules.network != "offline"
            or len(rules.targets) != 1
            or rules.collector not in (None, os.environ["RUNTIME_OTLP_ENDPOINT"])
            or next(iter(rules.targets.values())).proxy() != gateway.destination
        ):
            raise SystemExit("Expected an enrolled offline deployment")
        gateway.check()
        if not rules.resolve(gateway.deployment()):
            raise SystemExit("Unexpected offline deployment")
    if role == "worker" and os.environ.get("RUNTIME_KVM_IMAGE"):
        check_launcher()
        Path("/run/commission/checked").touch(exist_ok=False)
    os.execvp("polyagent-runtime", ["polyagent-runtime", *sys.argv[1:]])


if __name__ == "__main__":
    main()
