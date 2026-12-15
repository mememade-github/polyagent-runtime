"""Trusted Linux launcher. The command and workspace cross stdin into a fresh KVM guest."""

import json
import os
import re
import selectors
import subprocess
import time
from dataclasses import dataclass
from hashlib import sha256

IMAGE = re.compile(r"sha256:[a-f0-9]{64}")
FILE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*(/[A-Za-z0-9_-][A-Za-z0-9_.-]*)*")
MAX_INPUT = 262144
MAX_OUTPUT = 180224
TMPFS = "rw,noexec,nosuid,nodev,size=144m"
DOCKER = ["/usr/bin/docker", "--host=unix:///var/run/docker.sock"]
ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"}


class ExecutionError(ValueError):
    """Public codes only. Do not forward daemon diagnostics or guest data as errors."""


def payload(files: dict[str, str], argv: list[str]) -> bytes:
    if (
        not isinstance(files, dict)
        or len(files) > 128
        or any(
            not isinstance(name, str)
            or len(name) > 200
            or not FILE.fullmatch(name)
            or not isinstance(data, str)
            or "\0" in data
            for name, data in files.items()
        )
        or not isinstance(argv, list)
        or not 1 <= len(argv) <= 64
        or not all(isinstance(a, str) and "\0" not in a and len(a) <= 8192 for a in argv)
        or not argv[0]
    ):
        raise ExecutionError("invalid_job")
    data = json.dumps({"files": files, "argv": argv}, sort_keys=True).encode() + b"\n"
    if len(data) > MAX_INPUT:
        raise ExecutionError("job_too_large")
    return data


def _docker(*args):
    return subprocess.check_output(
        [*DOCKER, *args], env=ENV, stderr=subprocess.DEVNULL, timeout=15, text=True
    ).strip()


def _exchange(container, data, check):
    # The Docker CLI can detach from the output stream on input EOF. Keep stdin
    # open until we receive a complete reply. Bound both directions and elapsed time.
    with (
        subprocess.Popen(
            [*DOCKER, "start", "-ai", container],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=ENV,
            bufsize=0,
        ) as proc,
        selectors.DefaultSelector() as poll,
    ):
        end = time.monotonic() + 40
        poll.register(proc.stdin, selectors.EVENT_WRITE)
        poll.register(proc.stdout, selectors.EVENT_READ)
        reply = bytearray()
        try:
            while b"\n" not in reply:
                remaining = end - time.monotonic()
                ready = poll.select(max(0, min(remaining, 0.5) if check else remaining))
                if time.monotonic() >= end:
                    raise ExecutionError("executor_timeout")
                if not ready and check:
                    check()
                for key, _ in ready:
                    if key.fileobj is proc.stdin:
                        data = data[os.write(key.fd, data[:4096]) :]
                        if not data:
                            poll.unregister(proc.stdin)
                    else:
                        chunk = os.read(key.fd, 8192)
                        if not chunk or len(reply) + len(chunk) > MAX_OUTPUT:
                            raise ExecutionError("executor_unavailable")
                        reply.extend(chunk)
            proc.stdin.close()
            if data or proc.wait(timeout=5):
                raise ExecutionError("executor_unavailable")
            return json.loads(reply)
        finally:
            if proc.poll() is None:
                proc.terminate()


@dataclass(frozen=True)
class Executor:
    image: str
    kvm_gid: int

    def __post_init__(self):
        if (
            not IMAGE.fullmatch(self.image)
            or type(self.kvm_gid) is not int
            or not 0 < self.kvm_gid < 2**31
        ):
            raise ExecutionError("invalid_executor")

    def run(self, files: dict[str, str], argv: list[str], *, before_start=None, check=None) -> dict:
        data = payload(files, argv)
        try:
            return self._launch(data, before_start, check)
        except (
            OSError,
            subprocess.SubprocessError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
            IndexError,
        ):
            raise ExecutionError("executor_unavailable") from None

    def _launch(self, data, before_start, check):
        user = f"65532:{self.kvm_gid}"
        container = _docker(
            "create",
            "-i",
            "--pull=never",
            "--log-driver=none",
            "--label=org.polyagent.executor=kvm",
            "--user",
            user,
            "--read-only",
            "--network=none",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            f"--tmpfs=/tmp:{TMPFS}",
            "--memory=896m",
            "--memory-swap=896m",
            "--cpus=1",
            "--pids-limit=32",
            "--device=/dev/kvm:/dev/kvm:rw",
            self.image,
        )
        if not re.fullmatch(r"[a-f0-9]{64}", container):
            raise ExecutionError("invalid_container")
        try:
            spec = json.loads(_docker("inspect", container))[0]
            cfg = spec["HostConfig"]
            if (
                spec["Id"] != container
                or spec["Image"] != self.image
                or spec["Config"]["User"] != user
                or spec["Mounts"]
                or cfg["Binds"]
                or cfg.get("Mounts")
                or cfg.get("VolumesFrom")
                or cfg["Privileged"]
                or cfg["DeviceRequests"]
                or cfg["DeviceCgroupRules"]
                or cfg["Tmpfs"] != {"/tmp": TMPFS}
                or cfg["PidMode"]
                or cfg["IpcMode"] != "private"
                or cfg["MemorySwap"] != 896 << 20
                or cfg["NetworkMode"] != "none"
                or not cfg["ReadonlyRootfs"]
                or cfg["CapAdd"]
                or cfg["CapDrop"] != ["ALL"]
                or cfg["Devices"]
                != [
                    {
                        "PathOnHost": "/dev/kvm",
                        "PathInContainer": "/dev/kvm",
                        "CgroupPermissions": "rw",
                    }
                ]
                or "no-new-privileges" not in cfg["SecurityOpt"]
                or cfg["Memory"] != 896 << 20
                or cfg["PidsLimit"] != 32
                or cfg["NanoCpus"] != 1000000000
                or cfg["LogConfig"]["Type"] != "none"
            ):
                raise ExecutionError("unsafe_executor")
            if before_start:
                before_start()
            result = _exchange(container, data, check)
            if not isinstance(result, dict) or result.get("status") not in (
                "exited",
                "signalled",
                "timeout",
                "launch_error",
            ):
                raise ExecutionError("invalid_receipt")
            return {**result, "image": self.image, "input_sha256": sha256(data).hexdigest()}
        finally:
            # Only the complete ID returned by our own successful create.
            _docker("stop", "--time=1", container)
            _docker("rm", container)
