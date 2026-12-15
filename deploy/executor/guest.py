"""Inside the guest only. Execute one command in a disposable, unprivileged workspace."""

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


def artifact():
    # A single flat output on the guest tmpfs. Never follow a link or wait on a pipe.
    try:
        fd = os.open(WORK / "build.out", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                return None
            data = handle.read((1 << 20) + 1)
            after = os.fstat(fd)
            if not 0 < len(data) <= 1 << 20 or before.st_mtime_ns != after.st_mtime_ns:
                return None
            return {"bytes": len(data), "sha256": sha256(data).hexdigest()}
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


def execute(job):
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
    argv = job["argv"]
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
        raise ValueError("Invalid command")
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        restrict()
        env = {"HOME": "/work", "PATH": "/usr/local/bin:/bin", "LANG": "C.UTF-8"}
        build = argv[0] == "python-build"
        details = {}
        if build or argv[0] == "python-locked":
            lock = job["files"].get("wheels.lock")
            try:
                paths = wheels(lock, Path("/wheels"))
            except ValueError as exc:
                return {"status": "dependency_error", "reason": str(exc)}
            if build and (WORK / "build.out").exists():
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
            observed = artifact()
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
        nonce.decode("ascii"), json.dumps(execute(json.loads(raw)), ensure_ascii=True), flush=True
    )
