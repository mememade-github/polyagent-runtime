"""Trusted Linux launcher. The command and workspace cross stdin into a fresh KVM guest."""

import json
import os
import re
import selectors
import subprocess
import time
from dataclasses import dataclass
from hashlib import sha256

from . import alerts

IMAGE = re.compile(r"sha256:[a-f0-9]{64}")
FILE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*(/[A-Za-z0-9_-][A-Za-z0-9_.-]*)*")
MAX_INPUT = 262144
MAX_OUTPUT = 180224
TMPFS = "rw,noexec,nosuid,nodev,size=144m"
# The PTY launcher also carries the 384 MiB guest, tmpfs and QEMU overhead.
MIN_TERMINAL_MIB = 768
LAUNCHER_MIB = 896
DOCKER = ["/usr/bin/docker", "--host=unix:///var/run/docker.sock"]
ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"}


def _refused(code, container):
    alerts.report(code, container=container if re.fullmatch(r"[a-f0-9]{64}", container) else None)
    return ExecutionError(code)


class ExecutionError(ValueError):
    """Public codes only. Do not forward daemon diagnostics or guest data as errors."""


def payload(files: dict[str, str], argv: list[str] | None, *, screen=None, browser=None) -> bytes:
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
    ):
        raise ExecutionError("invalid_job")
    if browser is not None:
        if not isinstance(browser, dict) or argv is not None or screen is not None:
            raise ExecutionError("invalid_job")
        job = {"files": files, "browser": browser}
    elif (
        not isinstance(argv, list)
        or not 1 <= len(argv) <= 64
        or not all(isinstance(a, str) and "\0" not in a and len(a) <= 8192 for a in argv)
        or not argv[0]
    ):
        raise ExecutionError("invalid_job")
    else:
        job = {"files": files, "argv": argv}
    if screen is not None:
        if not isinstance(screen, tuple) or len(screen) != 2:
            raise ExecutionError("invalid_screen")
        rows, columns = screen
        if not all(type(v) is int and 1 <= v <= 500 for v in screen):
            raise ExecutionError("invalid_screen")
        job = {"files": files, "terminal": {"argv": argv, "rows": rows, "columns": columns}}
    data = json.dumps(job, sort_keys=True).encode() + b"\n"
    if len(data) > MAX_INPUT:
        raise ExecutionError("job_too_large")
    return data


def _docker(*args, timeout=15):
    return subprocess.check_output(
        [*DOCKER, *args], env=ENV, stderr=subprocess.DEVNULL, timeout=timeout, text=True
    ).strip()


def _verify_memory(container, mib):
    limits = _docker(
        "exec",
        container,
        "cat",
        "/sys/fs/cgroup/memory.max",
        "/sys/fs/cgroup/memory.swap.max",
        timeout=2,
    )
    if limits.splitlines() != [str(mib << 20), "0"]:
        raise _refused("unsafe_executor", container)


def _daemon():
    value = _docker("info", "--format", "{{.ID}}")
    if not value:
        raise ExecutionError("daemon_unavailable")
    return sha256(value.encode()).hexdigest()


def _present(container):
    return _docker("ps", "-aq", "--no-trunc", "--filter", "id=" + container)


def _remove(container):
    _docker("stop", "--time=1", container)
    _docker("rm", container)
    if _present(container):
        raise ExecutionError("guest_cleanup_failed")


def _resources(data):
    required = {"child_cpu_us", "child_max_rss_kib", "staged_bytes", "boot_ns"}
    optional = {"memory_peak_bytes", "read_bytes", "written_bytes"}
    if (
        not isinstance(data, dict)
        or data.keys() != required | optional
        or any(
            not (value is None and key in optional)
            and (type(value) is not int or not 0 <= value < 2**63)
            for key, value in data.items()
        )
        or (data["read_bytes"] is None) != (data["written_bytes"] is None)
    ):
        raise ExecutionError("invalid_receipt")
    return data


def _exit_state(container):
    # Inspect a lost exchange before removing the launcher. Never copy diagnostics.
    try:
        state = json.loads(_docker("inspect", "--format", "{{json .State}}", container))
        if (
            state.get("Status") == "exited"
            and type(state.get("ExitCode")) is int
            and type(state.get("OOMKilled")) is bool
        ):
            return {"exit_code": state["ExitCode"], "oom_killed": state["OOMKilled"]}
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
        pass
    return None


def _exchange(container, data, check, handle=None, control_guard=None):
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
        end = time.monotonic() + (115 if handle else 40)
        poll.register(proc.stdin, selectors.EVENT_WRITE)
        poll.register(proc.stdout, selectors.EVENT_READ)
        reply = bytearray()
        pending = None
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
                        if pending is not None:
                            # One writable Linux pipe, one writer and a record within
                            # PIPE_BUF. Serialize the write itself with revocation.
                            with control_guard(pending) as authorized:
                                record = data if authorized else b"null\n"
                                if os.write(key.fd, record) != len(record):
                                    raise ExecutionError("incomplete_control_dispatch")
                            pending = None
                            data = b""
                        else:
                            data = data[os.write(key.fd, data[:4096]) :]
                        if not data:
                            poll.unregister(proc.stdin)
                    else:
                        chunk = os.read(key.fd, 8192)
                        if not chunk or len(reply) + len(chunk) > MAX_OUTPUT:
                            raise ExecutionError("executor_unavailable")
                        reply.extend(chunk)
                        if handle and b"\n" in reply:
                            frame = json.loads(reply)
                            if "terminal" in frame:
                                if data:
                                    raise ExecutionError("invalid_receipt")
                                command = handle(frame["terminal"])
                                data = json.dumps(command, ensure_ascii=True).encode() + b"\n"
                                if len(data) > 4096:
                                    raise ExecutionError("terminal_input_limit")
                                if control_guard and command:
                                    if len(data) > os.fpathconf(proc.stdin.fileno(), "PC_PIPE_BUF"):
                                        raise ExecutionError("terminal_input_limit")
                                    pending = command
                                poll.register(proc.stdin, selectors.EVENT_WRITE)
                                reply.clear()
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

    def daemon_id(self):
        try:
            return _daemon()
        except (OSError, subprocess.SubprocessError):
            raise ExecutionError("daemon_unavailable") from None

    def reclaim(self, container, daemon):
        """Reconcile an abandoned dispatch on its original trusted control host."""
        if not re.fullmatch(r"[a-f0-9]{64}", container):
            raise _refused("invalid_container", container)
        try:
            if _daemon() != daemon:
                raise _refused("wrong_executor_host", container)
            visible = _present(container)
            if not visible:
                if _daemon() != daemon:
                    raise _refused("wrong_executor_host", container)
                return
            try:
                spec = json.loads(_docker("inspect", container))[0]
                if (
                    visible != container
                    or spec["Id"] != container
                    or spec["Image"] != self.image
                    or spec["Config"]["Labels"].get("org.polyagent.executor") != "kvm"
                ):
                    raise _refused("wrong_container", container)
                _remove(container)
            except subprocess.CalledProcessError:
                # The launcher also removes the guest when it sees cancellation.
                # Confirm absence on the recorded daemon. Never retry a removal.
                if _daemon() != daemon:
                    raise _refused("wrong_executor_host", container) from None
                if _present(container):
                    raise
            if _daemon() != daemon:
                raise _refused("wrong_executor_host", container)
        except (
            OSError,
            subprocess.SubprocessError,
            json.JSONDecodeError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
        ):
            raise ExecutionError("guest_cleanup_failed") from None

    def run(
        self,
        files: dict[str, str],
        argv: list[str] | None,
        *,
        before_start=None,
        check=None,
        screen=None,
        browser=None,
        handle=None,
        control_guard=None,
    ) -> dict:
        if (screen is None) != (handle is None):
            raise ExecutionError("invalid_screen")
        data = payload(files, argv, screen=screen, browser=browser)
        try:
            return self._launch(data, before_start, check, handle, control_guard, browser)
        except (
            OSError,
            subprocess.SubprocessError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
            IndexError,
        ):
            raise ExecutionError("executor_unavailable") from None

    def _launch(self, data, before_start, check, handle, control_guard, browser):
        exporting = json.loads(data).get("argv", [""])[0] == "python-export"
        uploading = browser is not None and "upload" in browser
        collecting = browser is not None and "collection" in browser
        interactions = browser is not None and "action" in browser
        browser = browser is not None
        memory = 3072 if browser else LAUNCHER_MIB
        tmpfs = "rw,noexec,nosuid,nodev,size=896m" if browser else TMPFS
        released = None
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
            f"--tmpfs=/tmp:{tmpfs}",
            f"--memory={memory}m",
            f"--memory-swap={memory}m",
            "--cpus=1",
            "--cgroupns=private",
            "--pids-limit=32",
            "--device=/dev/kvm:/dev/kvm:rw",
            self.image,
        )
        if not re.fullmatch(r"[a-f0-9]{64}", container):
            raise _refused("invalid_container", container)

        millicpus = 1000

        def inspect(*, updated=False):
            raw = (
                _docker("inspect", container, timeout=2)
                if updated
                else _docker("inspect", container)
            )
            spec = json.loads(raw)[0]
            cfg = spec["HostConfig"]
            profile = spec["Config"]["Labels"].get("org.polyagent.resources")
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
                or cfg["Tmpfs"] != {"/tmp": tmpfs}
                or browser
                and spec["Config"]["Labels"].get("org.polyagent.browser") != "chromium-1259"
                or exporting
                and spec["Config"]["Labels"].get("org.polyagent.export") != "1"
                or uploading
                and spec["Config"]["Labels"].get("org.polyagent.upload") != "1"
                or collecting
                and spec["Config"]["Labels"].get("org.polyagent.collection") != "1"
                or interactions
                and spec["Config"]["Labels"].get("org.polyagent.controls") != "1"
                or profile not in (None, "1")
                or profile
                and cfg.get("CgroupnsMode") != "private"
                or cfg["PidMode"]
                or cfg["IpcMode"] != "private"
                or cfg["MemorySwap"] != memory << 20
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
                or cfg["Memory"] != memory << 20
                or cfg["PidsLimit"] != 32
                or cfg["NanoCpus"] != millicpus * 1_000_000
                or updated
                and spec["State"]["Status"] != "running"
                or cfg["LogConfig"]["Type"] != "none"
            ):
                raise _refused("unsafe_executor", container)

            return profile

        reading = {"status": "unconfirmed", "resources": None}
        started = None
        try:
            profile = inspect()
            if handle or before_start:
                daemon = _daemon()

            def check_guest():
                if _daemon() != daemon:
                    raise _refused("wrong_executor_host", container)
                inspect()

            def checked_handle(frame):
                nonlocal millicpus, memory
                if "preview" in frame:
                    check_guest()
                action = handle(frame)
                if action is not None:
                    check_guest()
                    if check:
                        check()
                    if action["action"] in ("cpu", "memory"):
                        # Only the trusted controller can change the launcher.
                        # Nothing about this operation goes down the guest pipe.
                        cpu = action["action"] == "cpu"
                        target = action["millicpus" if cpu else "memory_mib"]
                        low, high = (500, 1000) if cpu else (MIN_TERMINAL_MIB, LAUNCHER_MIB)
                        if (
                            not control_guard
                            or type(target) is not int
                            or not low <= target <= high
                        ):
                            raise ExecutionError("invalid_control")
                        with control_guard(action) as allowed:
                            if not allowed:
                                return None
                            if cpu:
                                _docker(
                                    "update", f"--cpus={target / 1000:.3f}", container, timeout=2
                                )
                                millicpus = target
                            else:
                                _docker(
                                    "update",
                                    f"--memory={target}m",
                                    f"--memory-swap={target}m",
                                    container,
                                    timeout=2,
                                )
                                memory = target
                            inspect(updated=True)
                            if not cpu:
                                _verify_memory(container, memory)
                        return None
                return action

            if before_start:
                released = before_start(container, daemon)
            started = time.monotonic_ns()
            result = _exchange(
                container, data, check, checked_handle if handle else None, control_guard
            )
            if profile:
                if not isinstance(result, dict) or result.keys() != {"guest", "resources"}:
                    raise ExecutionError("invalid_receipt")
                reading["resources"] = _resources(result["resources"])
                result = result["guest"]
            statuses = (
                ("observed", "browser_error", "timeout")
                if browser
                else (
                    "exited",
                    "signalled",
                    "timeout",
                    "launch_error",
                    "dependency_error",
                    "artifact_error",
                )
            )
            if not isinstance(result, dict) or result.get("status") not in statuses:
                raise ExecutionError("invalid_receipt")
            reading["status"] = result["status"]
            return {**result, "image": self.image, "input_sha256": sha256(data).hexdigest()}
        except ExecutionError as exc:
            if str(exc) in ("executor_timeout", "invalid_receipt"):
                reading["status"] = str(exc)
            raise
        finally:
            if released and started is not None:
                reading["exchange_ns"] = time.monotonic_ns() - started
                if reading["status"] in ("unconfirmed", "executor_timeout", "invalid_receipt"):
                    reading["launcher_exit"] = _exit_state(container)
            # Only the complete ID returned by our own successful create.
            _remove(container)
            if released:
                if _daemon() != daemon:
                    raise _refused("wrong_executor_host", container)
                released(reading)
