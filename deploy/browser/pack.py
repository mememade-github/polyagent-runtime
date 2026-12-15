"""Pack only a reviewed Playwright driver, Chromium shell and their guest libraries."""

import json
import shutil
import subprocess
from pathlib import Path

dest = Path("/extension")

driver = dest / "browser/driver/package"
if json.loads((driver / "package.json").read_text())["version"] != "1.66.0":
    raise ValueError("Unexpected driver")
if any(path.is_symlink() for path in dest.rglob("*")):
    raise ValueError("Stage regular files only")


def include(path):
    if not path.is_file():
        return
    target = dest / path.relative_to("/")
    target.parent.mkdir(exist_ok=True, parents=True)
    if not target.exists():
        shutil.copyfile(path, target)
        target.chmod(0o755)


for executable in (dest / "browser/driver/node", dest / "browser/chrome/chrome-headless-shell"):
    libs = subprocess.check_output(["ldd", str(executable)], text=True)
    if "not found" in libs:
        raise RuntimeError(libs)
    for line in libs.splitlines():
        lib = line.split("=>")[-1].strip().split()[0]
        if lib.startswith("/"):
            include(Path(lib))
for base in ["/etc/fonts", "/usr/share/fonts", "/usr/share/fontconfig"]:
    for path in Path(base).rglob("*"):
        include(path)
for name in [
    "libnss_files.so.2",
    "libnss_dns.so.2",
    "libnssckbi.so",
    "libfreebl3.so",
    "libsoftokn3.so",
    "libfreeblpriv3.so",
    "libsqlite3.so.0",
    "libnssutil3.so",
]:
    include(Path("/lib/x86_64-linux-gnu") / name)
for name in ["passwd", "group", "nsswitch.conf"]:
    include(Path("/etc") / name)
paths = sorted(str(p.relative_to(dest)) for p in dest.rglob("*"))
with open("browser.cpio", "xb") as f:
    subprocess.run(
        ["cpio", "-o", "-H", "newc", "--quiet", "--owner=0:0"],
        text=True,
        input="\n".join(paths) + "\n",
        stdout=f,
        cwd=dest,
        check=True,
    )
