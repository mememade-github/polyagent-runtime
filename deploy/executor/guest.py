"""Inside the guest only. Execute one command in a disposable, unprivileged workspace."""

import base64
import json
import os
import re
import resource
import signal
import stat
import subprocess
import tempfile
from hashlib import sha256
from pathlib import Path

WORK = Path("/work")
OUTPUT = 8192


def wheels(lock, source):
    """Check only canonical flat filenames. Neither unpack nor import package code here."""
    if lock is None:
        raise ValueError("missing_lock")
    rows = lock.splitlines()
    if not 1 <= len(rows) <= 16:
        raise ValueError("invalid_lock")
    paths = []
    names = set()
    size = 0
    for row in rows:
        match = re.fullmatch(
            r"([a-f0-9]{64})  (([A-Za-z0-9_]{1,64})-[A-Za-z0-9_.+!]{1,64}-py3-none-any\.whl)",
            row,
        )
        if not match or match[3].lower() in names:
            raise ValueError("invalid_lock")
        names.add(match[3].lower())
        path = source / match[2]
        if path.is_symlink() or not path.is_file():
            raise ValueError("missing_wheel")
        size += path.stat().st_size
        if size > 8 << 20:
            raise ValueError("wheel_limit")
        if sha256(path.read_bytes()).hexdigest() != match[1]:
            raise ValueError("wheel_mismatch")
        paths.append(path)
    return paths


def artifact(name="build.out", *, export=False):
    # A single flat output on the guest tmpfs. Never follow a link or wait on a pipe.
    try:
        fd = os.open(WORK / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                return None
            maximum = 48 * 1024 if export else 1 << 20
            if not 0 < before.st_size <= maximum:
                return None
            data = handle.read(maximum + 1)
            after = os.fstat(fd)
            if (
                len(data) != before.st_size
                or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ctime_ns != after.st_ctime_ns
                or after.st_nlink != 1
                or not os.path.samestat(after, os.lstat(WORK / name))
            ):
                return None
            item = {"bytes": len(data), "sha256": sha256(data).hexdigest()}
            if export:
                item["data"] = base64.b64encode(data).decode()
            return item
    except OSError:
        return None


def restrict():
    for kind, limit in (
        (resource.RLIMIT_AS, 96 << 20),
        (resource.RLIMIT_CPU, 5),
        (resource.RLIMIT_NPROC, 24),
        (resource.RLIMIT_NOFILE, 64),
        (resource.RLIMIT_FSIZE, 1 << 20),
        (resource.RLIMIT_CORE, 0),
    ):
        resource.setrlimit(kind, (limit, limit))


def read_control(end):
    import select
    import time

    # A controller can stall even partway through a record. Never wait
    # beyond the command deadline or apply a late reply.
    line = bytearray()
    while not line.endswith(b"\n"):
        remaining = end - time.monotonic()
        if remaining <= 0 or not select.select([0], [], [], remaining)[0]:
            return None
        chunk = os.read(0, 4096 - len(line))
        if not chunk:
            raise ValueError("Invalid terminal control")
        line.extend(chunk)
    return json.loads(line)


def interact(cmd, nonce):
    """Give the child a PTY. The serial console stays with the guest supervisor."""
    import codecs
    import errno
    import fcntl
    import termios
    import time
    import tty

    # The guest supervisor starts no threads. The child must acquire the
    # controlling terminal after setsid and before executing the submitted program.
    if len(list(Path("/proc/self/task").iterdir())) != 1:
        raise RuntimeError("Expected a single-threaded supervisor")
    from _guest_preview import Previews

    subprocess.run(["/bin/busybox", "ip", "link", "set", "lo", "up"], check=True)
    previews = Previews()
    preview = None
    tty.setraw(0)
    master, slave = os.openpty()
    os.set_blocking(master, False)
    termios.tcsetwinsize(slave, (cmd["rows"], cmd["columns"]))

    def take_terminal():
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    try:
        child = subprocess.Popen(
            cmd["argv"],
            cwd=WORK,
            env={"HOME": "/work", "PATH": "/usr/local/bin:/bin", "LANG": "C.UTF-8", "TERM": "dumb"},
            stdin=slave,
            stdout=slave,
            stderr=slave,
            user=10001,
            group=10001,
            extra_groups=[],
            umask=0o077,
            start_new_session=True,
            preexec_fn=take_terminal,  # noqa: PLW1509 -- single-threaded guest only
        )
    except OSError as exc:
        return {"status": "launch_error", "errno": exc.errno}
    finally:
        os.close(slave)
    end = time.monotonic() + 90
    output = bytearray()
    received = 0
    ack = None

    def collect():
        nonlocal received
        try:
            block = os.read(master, 4096)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EIO):
                raise
            return False
        received += len(block)
        output.extend(block[: OUTPUT - len(output)])
        return bool(block)

    def snapshot(final=False):
        # An input character can span two PTY reads. Do not emit a partial suffix.
        value = codecs.utf_8_decode(bytes(output), "replace", final)[0]
        text = value.replace("\0", "�").encode()
        return {
            "pid": child.pid,
            "stdout": text[:OUTPUT].decode("utf-8", "ignore"),
            "stdout_truncated": received > OUTPUT or len(text) > OUTPUT,
            "ack": ack,
        }

    while child.poll() is None:
        if time.monotonic() >= end:
            os.killpg(child.pid, signal.SIGKILL)
            child.wait()
            status = "timeout"
            break
        for _ in range(16):
            if not collect():
                break
        frame = snapshot()
        if preview is not None:
            frame["preview"] = preview
            preview = None
        print(nonce, json.dumps({"terminal": frame}, ensure_ascii=True), flush=True)
        ack = None
        control = read_control(end)
        if time.monotonic() >= end:
            continue
        if control and control["action"] in ("probe", "preview"):
            preview = previews.respond(child, control, end)
        elif control:
            ack = {"id": control["id"], "status": "applied"}
            try:
                if child.poll() is not None:
                    ack["status"] = "closed"
                elif control["action"] == "write":
                    data = control["text"].encode()
                    ack["bytes"] = os.write(master, data)
                    if ack["bytes"] != len(data):
                        ack["status"] = "partial"
                elif control["action"] == "resize":
                    termios.tcsetwinsize(master, (control["rows"], control["columns"]))
                elif control["action"] == "interrupt":
                    os.killpg(child.pid, signal.SIGINT)
                elif control["action"] == "stop":
                    os.killpg(child.pid, signal.SIGKILL)
                else:
                    ack["status"] = "refused"
            except OSError:
                ack["status"] = "rejected"
        time.sleep(max(0, min(0.2, end - time.monotonic())))
    else:
        status = "exited" if child.returncode >= 0 else "signalled"
    for _ in range(16):
        if not collect():
            break
    return {**snapshot(final=True), "code": child.returncode, "status": status}


def execute(job, nonce):
    if os.getuid() != 0 or WORK.stat().st_uid != 10001:
        raise RuntimeError("Invalid guest mount")
    if any(Path(path).exists() for path in ("/run/docker.sock", "/dev/kvm")):
        raise RuntimeError("Unexpected device")
    if any(
        line.split(":")[0].strip() != "lo"
        for line in Path("/proc/net/dev").read_text().splitlines()[2:]
    ):
        raise RuntimeError("Unexpected guest network")
    userns = Path("/proc/sys/user/max_user_namespaces")
    if userns.exists():
        userns.write_text("0")
    for name, content in job["files"].items():
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*(/[A-Za-z0-9_-][A-Za-z0-9_.-]*)*", name):
            raise ValueError("Invalid guest path")
        target = WORK / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("x", encoding="utf-8") as handle:
            handle.write(content)
        os.chown(target, 10001, 10001)
        for parent in target.parents:
            if parent == WORK:
                break
            os.chown(parent, 10001, 10001)
    if "browser" in job:
        with tempfile.TemporaryFile() as reply:
            try:
                proc = subprocess.run(
                    ["/browser/driver/node", "/browser.js"],
                    cwd=WORK,
                    env={"HOME": "/tmp", "PATH": "/bin", "LANG": "C.UTF-8"},
                    input=json.dumps(job).encode(),
                    stdout=reply,
                    stderr=subprocess.DEVNULL,
                    user=10001,
                    group=10001,
                    extra_groups=[],
                    umask=0o077,
                    timeout=18,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return {"status": "timeout"}
            if proc.returncode or reply.tell() > 128 * 1024:
                return {"status": "browser_error"}
            reply.seek(0)
            return {"status": "observed", "observation": json.load(reply)}
    if "terminal" in job:
        restrict()
        if job["terminal"]["argv"] == ["python-cells"]:
            from _guest_compute import compute

            return compute(nonce, read_control)
        return interact(job["terminal"], nonce)
    argv = job["argv"]
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
        raise ValueError("Invalid command")
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        restrict()
        env = {"HOME": "/work", "PATH": "/usr/local/bin:/bin", "LANG": "C.UTF-8"}
        export = argv[0] == "python-export"
        name = "build.out"
        if export:
            if len(argv) < 3 or not re.fullmatch(
                r"[A-Za-z0-9_-]{1,64}\.(txt|log|png|wav)", argv[1]
            ):
                return {"status": "artifact_error", "reason": "invalid_selection"}
            name = argv[1]
            argv = ["python-build", *argv[2:]]
        build = argv[0] == "python-build"
        details = {}
        if build or argv[0] == "python-locked":
            lock = job["files"].get("wheels.lock")
            try:
                paths = wheels(lock, Path("/wheels"))
            except ValueError as exc:
                return {"status": "dependency_error", "reason": str(exc)}
            if build and os.path.lexists(WORK / name):
                return {"status": "artifact_error", "reason": "preexisting_output"}
            details["lock_sha256"] = sha256(lock.encode()).hexdigest()
            env["PYTHONPATH"] = os.pathsep.join(map(str, paths))
            argv = ["/usr/local/bin/python3.11", "-B", *argv[1:]]
        try:
            child = subprocess.Popen(
                argv,
                cwd=WORK,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                user=10001,
                group=10001,
                extra_groups=[],
                umask=0o077,
                start_new_session=True,
            )
        except OSError as exc:
            return {"status": "launch_error", "errno": exc.errno}
        try:
            code = child.wait(timeout=8)
            status = "exited" if code >= 0 else "signalled"
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGKILL)
            code = child.wait()
            status = "timeout"
        result = {"status": status, "code": code, **details}
        if build and code == 0 and status == "exited":
            observed = artifact(name, export=export)
            if observed is None:
                result.update(status="artifact_error", reason="invalid_output")
            else:
                result["artifact"] = observed
        for name, handle in (("stdout", out), ("stderr", err)):
            handle.seek(0)
            content = handle.read(OUTPUT + 1)
            encoded = content.decode("utf-8", "replace").replace("\0", "�").encode("utf-8")
            result[name] = encoded[:OUTPUT].decode("utf-8", "ignore")
            result[name + "_truncated"] = len(encoded) > OUTPUT
        return result


if __name__ == "__main__":
    nonce, raw = Path("/job").read_bytes().split(b"\n", 1)
    Path("/job").unlink()
    print(
        nonce.decode("ascii"),
        json.dumps(execute(json.loads(raw), nonce.decode("ascii")), ensure_ascii=True),
        flush=True,
    )
