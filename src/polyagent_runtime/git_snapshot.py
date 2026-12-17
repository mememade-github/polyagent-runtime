"""Read explicitly selected blobs on the owner's machine. No local checkout location reaches the API."""

import json
import os
import re
import selectors
import subprocess
import time
from hashlib import new
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from . import workspace as ws
from .executor import FILE

OID = r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$"


class SnapshotError(ValueError):
    pass


def _paths(names):
    if not 1 <= len(names) <= 128 or len(names) != len(set(names)):
        raise SnapshotError("invalid_selection")
    for name in names:
        parts = name.lower().split("/")
        if (
            not FILE.fullmatch(name)
            or len(name) > 200
            or any(
                part.split(".", 1)[0]
                in {"credentials", "secrets", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"}
                for part in parts
            )
            or parts[-1].endswith((".pem", ".key", ".p12", ".pfx", ".env"))
        ):
            raise SnapshotError("restricted_path")


class GitSource(BaseModel):
    """Owner attribution. Only the owner-side reader has access to the trusted commit."""

    model_config = ConfigDict(strict=True, extra="forbid")
    commit: str = Field(pattern=OID)
    blobs: dict[str, str] = Field(min_length=1, max_length=128)

    def check(self, files):
        _paths(self.blobs)
        if self.blobs.keys() != files.keys():
            raise SnapshotError("selection_mismatch")
        algorithm = "sha1" if len(self.commit) == 40 else "sha256"
        for path, content in files.items():
            data = content.encode()
            blob = b"blob %d\0" % len(data) + data
            if new(algorithm, blob, usedforsecurity=False).hexdigest() != self.blobs[path]:
                raise SnapshotError("blob_mismatch")


def _listing(command, **options):
    """Stop reading once the output cannot fit 128 paths of 200 ASCII bytes."""
    limit = 128 * 201
    data = bytearray()
    with subprocess.Popen(command, stdout=subprocess.PIPE, **options) as proc:
        deadline = time.monotonic() + 10
        try:
            with selectors.DefaultSelector() as poll:
                poll.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0 or not poll.select(left):
                        raise SnapshotError("tree_timeout")
                    block = os.read(proc.stdout.fileno(), limit + 1 - len(data))
                    if not block:
                        break
                    data.extend(block)
                    if len(data) > limit:
                        raise SnapshotError("invalid_selection")
            if proc.wait(timeout=deadline - time.monotonic()) or not data.endswith(b"\0"):
                raise SnapshotError("tree_unavailable")
        finally:
            if proc.poll() is None:
                proc.kill()
    return data[:-1].decode("ascii").split("\0")


def prepare(repository, commit, paths, version, *, trees=()):
    """Emit a workspace PUT body for review. Never check out, fetch or run project code."""
    _paths([*paths, *trees])
    if not re.fullmatch(OID, commit) or not 0 <= version < 2**63 - 1:
        raise SnapshotError("invalid_revision")
    root = Path(repository).resolve(strict=True)
    git_dir = root / ".git"
    if (
        root != Path(os.path.abspath(repository))
        or git_dir.is_symlink()
        or not git_dir.is_dir()
        or (git_dir / "commondir").exists()
        or (git_dir / "objects").is_symlink()
        or (git_dir / "objects/info/alternates").exists()
    ):
        raise SnapshotError("requires_standalone_checkout")

    def git(*args, listing=False):
        command = [
            "git",
            "--no-pager",
            "--no-replace-objects",
            "--no-lazy-fetch",
            "--literal-pathspecs",
            "--git-dir=" + str(git_dir),
            "-c",
            "protocol.allow=never",
            *args,
        ]
        options = {
            "cwd": root,
            "stdin": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "env": {
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
            },
        }
        if listing:
            return _listing(command, **options)
        return subprocess.check_output(command, timeout=10, **options)

    if (
        git("rev-parse", "--verify", commit).strip() != commit.encode()
        or git("cat-file", "-t", commit) != b"commit\n"
    ):
        raise SnapshotError("expected_commit")
    selected = list(paths)
    for folder in trees:
        prefix = folder + "/"
        names = git("ls-tree", "-rz", "--name-only", commit, "--", prefix, listing=True)
        if not all(name.startswith(prefix) for name in names):
            raise SnapshotError("path_unavailable")
        selected.extend(names)
        _paths(selected)
    files, blobs = {}, {}
    remaining = 100_000
    for path in sorted(selected):
        record = git("ls-tree", "-z", "-l", commit, "--", path)
        info, _, name = record.partition(b"\t")
        if name != path.encode() + b"\0":
            raise SnapshotError("path_unavailable")
        mode, kind, oid, size = info.split()
        if mode not in (b"100644", b"100755") or kind != b"blob":
            raise SnapshotError("regular_files_only")
        remaining -= int(size)
        if remaining < 0:
            raise SnapshotError("upload_too_large")
        blobs[path] = oid.decode("ascii")
        files[path] = git("cat-file", "blob", blobs[path]).decode("utf-8")
    ws.validate(files)
    source = GitSource(commit=commit, blobs=blobs)
    source.check(files)
    body = {"files": files, "if_version": version, "git_source": source.model_dump()}
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"))
    if len(encoded) + 1 > 100_000:
        raise SnapshotError("upload_too_large")
    return encoded
