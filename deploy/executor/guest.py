"""Inside the guest only. Execute one command in a disposable, unprivileged workspace."""

import json
import os
import re
import resource
import signal
import subprocess
import tempfile
from pathlib import Path

WORK = Path("/work")
OUTPUT = 8192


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
        try:
            child = subprocess.Popen(
                argv,
                cwd=WORK,
                env={"HOME": "/work", "PATH": "/usr/local/bin:/bin", "LANG": "C.UTF-8"},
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
        result = {"status": status, "code": code}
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
