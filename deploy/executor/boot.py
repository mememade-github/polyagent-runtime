"""Run one guest with hardware acceleration. Accept no caller-controlled QEMU options."""

import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

MAX_INPUT = 262144


def boot():
    if os.geteuid() == 0 or not Path("/dev/kvm").is_char_device():
        raise RuntimeError("KVM unavailable")
    if any(name != "lo" for _, name in socket.if_nameindex()):
        raise RuntimeError("Unexpected network")
    if any(Path(p).exists() for p in ("/run/docker.sock", "/run/containerd/containerd.sock")):
        raise RuntimeError("Management socket present")
    request = sys.stdin.buffer.readline(MAX_INPUT + 1)
    if len(request) > MAX_INPUT:
        raise ValueError("Input limit")
    nonce = secrets.token_hex(24)
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        root = Path(directory)
        payload = root / "job"
        payload.write_bytes(nonce.encode() + b"\n" + request)
        payload.chmod(0o600)
        archive = root / "guest.cpio"
        shutil.copyfile("/executor/base.cpio", archive)
        with archive.open("ab") as output:
            subprocess.run(
                ["cpio", "-o", "--format=newc", "--quiet", "--owner=0:0"],
                cwd=root,
                input=b"job\n",
                stdout=output,
                check=True,
            )
        proc = subprocess.run(
            [
                "qemu-system-x86_64",
                "-machine",
                "pc,accel=kvm",
                "-cpu",
                "host",
                "-m",
                "384M",
                "-smp",
                "1",
                "-no-reboot",
                "-nodefaults",
                "-no-user-config",
                "-nic",
                "none",
                "-display",
                "none",
                "-monitor",
                "none",
                "-serial",
                "stdio",
                "-sandbox",
                "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny",
                "-kernel",
                "/executor/linux",
                "-initrd",
                str(archive),
                "-append",
                "console=ttyS0 panic=-1 quiet loglevel=0 init=/init",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            timeout=30,
            check=True,
        )
        prefix = nonce.encode() + b" "
        matches = [line for line in proc.stdout.splitlines() if line.startswith(prefix)]
        if len(matches) != 1:
            raise RuntimeError("Guest did not produce a unique receipt")
        return json.loads(matches[0][len(prefix) :])


if __name__ == "__main__":
    print(json.dumps(boot(), ensure_ascii=True))
