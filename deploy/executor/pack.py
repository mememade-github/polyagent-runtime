"""Build a guest filesystem with BusyBox, Python and optional pinned wheels."""

import shutil
import subprocess
from pathlib import Path

from guest import wheels

guest = Path("/guest")
for name in ("bin", "dev", "proc", "work", "tmp", "etc"):
    (guest / name).mkdir(parents=True, exist_ok=True)


def install(source, name):
    target = guest / name.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    target.chmod(0o755)


# Never import or unpack a wheel during staging.
source = Path("wheelhouse")
manifest = source / "SHA256SUMS"
if manifest.is_symlink():
    raise ValueError("Invalid manifest")
allowed = wheels(manifest.read_text(), source) if manifest.exists() else []
if set(allowed) != set(source.glob("*.whl")):
    raise ValueError("Unexpected wheel")
for wheel in allowed:
    target = guest / "wheels" / wheel.name
    target.parent.mkdir(exist_ok=True)
    shutil.copyfile(wheel, target)
    target.chmod(0o444)

install("init", "init")
install("guest.py", "guest.py")
install("cells.py", "cells.py")
install("/usr/bin/busybox", "bin/busybox")
for name in ("sh", "cat", "ls", "env", "id", "sleep", "pwd", "uname", "grep", "find"):
    (guest / "bin" / name).symlink_to("busybox")
install("/usr/local/bin/python3.11", "/usr/local/bin/python3.11")
for name in ("python", "python3"):
    (guest / "usr/local/bin" / name).symlink_to("python3.11")
stdlib = Path("/usr/local/lib/python3.11")
shutil.copytree(
    stdlib,
    guest / stdlib.relative_to("/"),
    ignore=shutil.ignore_patterns(
        "site-packages", "__pycache__", "ensurepip", "idlelib", "tkinter", "_tkinter*.so"
    ),
)
install("preview.py", "usr/local/lib/python3.11/_guest_preview.py")
install("compute.py", "usr/local/lib/python3.11/_guest_compute.py")
dependencies = set()
for exe in (Path("/usr/local/bin/python3.11"), *stdlib.glob("lib-dynload/*.so")):
    if not (guest / exe.relative_to("/")).is_file():
        continue
    output = subprocess.check_output(["ldd", str(exe)], text=True)
    if "not found" in output:
        raise RuntimeError("Incomplete guest dependencies")
    for line in output.splitlines():
        path = line.split("=>")[-1].strip().split()[0]
        if path.startswith("/"):
            dependencies.add(Path(path))
for path in dependencies:
    install(path, path.as_posix())
(kernel,) = Path("/boot").glob("vmlinuz-*")
shutil.copyfile(kernel, "linux")
names = [str(p.relative_to(guest)) for p in sorted(guest.rglob("*"))]
with open("base.cpio", "xb") as archive:
    subprocess.run(
        ["cpio", "-o", "--format=newc", "--quiet"],
        input="\n".join(names) + "\n",
        cwd=guest,
        text=True,
        stdout=archive,
        check=True,
    )
