"""Run one guest with hardware acceleration. Accept no caller-controlled QEMU options."""

import json
import os
import resource
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MAX_INPUT = 262144


def terminal(command, prefix):
    """Relay bounded records in lockstep. The guest never selects a host operation."""

    def expired(*_):
        raise TimeoutError("Terminal lifetime exceeded")

    signal.signal(signal.SIGALRM, expired)
    signal.alarm(105)
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        while line := proc.stdout.readline(65537):
            if len(line) > 65536:
                raise ValueError("Invalid serial record")
            if not line.startswith(prefix):
                continue
            message = json.loads(line[len(prefix) :])
            if "terminal" not in message:
                return message
            print(json.dumps(message, ensure_ascii=True), flush=True)
            action = sys.stdin.buffer.readline(4096)
            if not action.endswith(b"\n"):
                raise ValueError("Invalid controller record")
            try:
                proc.stdin.write(action)
                proc.stdin.flush()
            except BrokenPipeError:
                # The guest can time out during a stalled controller read.
                # Still require a complete final receipt on stdout.
                continue
        raise RuntimeError("Terminal disconnected")
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=3)
        signal.alarm(0)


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
    browser = "browser" in json.loads(request)
    nonce = secrets.token_hex(24)
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        root = Path(directory)
        payload = root / "job"
        payload.write_bytes(nonce.encode() + b"\n" + request)
        payload.chmod(0o600)
        archive = root / "guest.cpio"
        shutil.copyfile("/executor/base.cpio", archive)
        with archive.open("ab") as output:
            if browser:
                with open("/executor/browser.cpio", "rb") as extension:
                    shutil.copyfileobj(extension, output)
                shutil.copyfile("/executor/browser.js", root / "browser.js")
                (root / "browser.js").chmod(0o444)
            subprocess.run(
                ["cpio", "-o", "--format=newc", "--quiet", "--owner=0:0"],
                cwd=root,
                input=b"job\nbrowser.js\n" if browser else b"job\n",
                stdout=output,
                check=True,
            )
        staged = sum(path.stat().st_size for path in root.iterdir())
        command = [
            "qemu-system-x86_64",
            "-machine",
            "pc,accel=kvm",
            "-cpu",
            "host",
            "-m",
            "1792M" if browser else "384M",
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
        ]
        if "terminal" in json.loads(request):
            return terminal(command, nonce.encode() + b" "), staged
        proc = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            timeout=30,
            check=True,
        )
        prefix = nonce.encode() + b" "
        matches = [line for line in proc.stdout.splitlines() if line.startswith(prefix)]
        if len(matches) != 1:
            raise RuntimeError("Guest did not produce a unique receipt")
        return json.loads(matches[0][len(prefix) :]), staged


def counters(staged):
    # The guest never supplies these fields. The launcher runs exactly one job.
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    values = {
        "child_cpu_us": round((children.ru_utime + children.ru_stime) * 1_000_000),
        "child_max_rss_kib": children.ru_maxrss,
        "staged_bytes": staged,
        "memory_peak_bytes": None,
        "read_bytes": None,
        "written_bytes": None,
    }
    group = Path("/sys/fs/cgroup")
    try:
        values["memory_peak_bytes"] = int((group / "memory.peak").read_text())
    except (OSError, ValueError):
        pass  # Older kernels may not expose memory.peak.
    try:
        lines = (group / "io.stat").read_text().splitlines()
        devices = [dict(field.split("=") for field in line.split()[1:]) for line in lines]
        if devices:
            read = sum(int(d["rbytes"]) for d in devices)
            written = sum(int(d["wbytes"]) for d in devices)
            values.update(read_bytes=read, written_bytes=written)
    except (OSError, ValueError, KeyError):
        pass  # Leave both unknown if the controller lacks complete device counters.
    return values


if __name__ == "__main__":
    start = time.monotonic_ns()
    guest, staged = boot()
    elapsed = time.monotonic_ns() - start
    print(
        json.dumps(
            {"guest": guest, "resources": {**counters(staged), "boot_ns": elapsed}},
            ensure_ascii=True,
        )
    )
