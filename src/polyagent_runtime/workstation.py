"""Owner-side selection and review. Only explicit text bytes cross the loopback API."""

import json
import os
import stat
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field

from . import workspace as ws
from .git_snapshot import _paths
from .storage import MAX_TOOL_CALLS, _digest


class Model(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Folder(Model):
    root: str
    files: dict[str, Literal["synthetic", "station", "private"]]
    outputs: list[str] = Field(default_factory=list)


class Selection(Model):
    target: str = Field(pattern=r"^[0-9a-f]{64}$")
    binding: str | None = Field(pattern=r"^[0-9a-f]{64}$")
    labels: dict[str, Literal["synthetic", "station"]]
    classification: Literal["synthetic", "station"]
    prompt: str = Field(min_length=1, max_length=4096)
    max_tool_calls: int = Field(ge=1, le=MAX_TOOL_CALLS)
    files: dict[str, str]

    def check(self):
        if (
            bool(self.binding) != bool(self.files)
            or self.labels.keys() != self.files.keys()
            or not self.prompt.strip()
            or ws.SECRET.search(self.prompt)
            or "\x00" in self.prompt
        ):
            raise ValueError("invalid_selection")
        if self.files:
            _paths(self.files)
        ws.validate(self.files)


@contextmanager
def directory(root, parts=()):
    path = Path(root)
    if not path.is_absolute() or str(path) != root or path.anchor != "/" or ".." in path.parts:
        raise ValueError("invalid_root")
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open("/", flags)
    try:
        for part in (*path.parts[1:], *parts):
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _identity(fd):
    info = os.fstat(fd)
    return [info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid]


def _read(folder, name, remaining):
    parts = name.split("/")
    with directory(folder.root, parts[:-1]) as parent:
        before = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > remaining:
            raise ValueError("invalid_file")
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if not os.path.samestat(before, os.fstat(fd)):
                raise ValueError("changed_file")
            data = stream.read(remaining + 1)
            after = os.fstat(fd)
            if (
                len(data) != before.st_size
                or before.st_ctime_ns != after.st_ctime_ns
                or before.st_mtime_ns != after.st_mtime_ns
            ):
                raise ValueError("changed_file")
            return data, [_identity(parent), _identity(fd), after.st_ctime_ns]


def select(target, folder, names, prompt, classification, limit):
    files, labels, stamps = {}, {}, {}
    binding = None
    if folder is not None:
        _paths(names)
        if any(folder.files.get(name) not in {"synthetic", "station"} for name in names):
            raise ValueError("outside_policy")
        with directory(folder.root) as root:
            remaining = 100_000
            for name in sorted(names):
                data, stamps[name] = _read(folder, name, remaining)
                remaining -= len(data)
                files[name] = data.decode()
                labels[name] = folder.files[name]
            with directory(folder.root) as check:
                if _identity(root) != _identity(check):
                    raise ValueError("changed_root")
            binding = _digest([folder.root, _identity(root), stamps])
    elif names:
        raise ValueError("folder_required")
    request = Selection(
        target=_digest(target),
        binding=binding,
        labels=labels,
        files=files,
        prompt=prompt,
        classification=classification,
        max_tool_calls=limit,
    )
    request.check()
    return request


def _review(details, approved):
    digest = _digest(details)
    if approved is None:
        print(json.dumps({**details, "digest": digest}, sort_keys=True))
        return False
    if digest != approved:
        raise ValueError("review_changed")
    return True


def _save(folder, output, raw, details, approved):
    _paths([output])
    if output not in folder.outputs or "/" in output or not output.endswith(".txt"):
        raise ValueError("outside_policy")
    with directory(folder.root) as root:
        details.update(
            root=folder.root,
            directory=_identity(root),
            output=output,
            bytes=len(raw),
            sha256=sha256(raw).hexdigest(),
        )
        if not _review(details, approved):
            return
        fd = os.open(
            output, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=root
        )
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(fd)
        os.fsync(root)
    print(json.dumps(details, sort_keys=True))


def operate(args, token, folder, prompt):
    with httpx.Client(
        base_url=f"http://127.0.0.1:{args.port}",
        headers={"Authorization": "Bearer " + token},
        trust_env=False,
        follow_redirects=False,
        timeout=20,
    ) as client:
        if args.action == "station-decide":
            client.post(
                f"/approvals/{args.approval}/decision",
                json={"digest": args.digest, "approve": args.allow},
            ).raise_for_status()
            print(json.dumps({"decision": str(args.approval), "approved": args.allow}))
            return
        target = client.get("/workstation").raise_for_status().json()
        target["port"] = args.port
        if args.action == "station-save":
            result = client.get(f"/runs/{args.run_id}/workspace").raise_for_status().json()
            if (
                result["run_status"] != "succeeded"
                or UUID(result["run_id"]) != args.run_id
                or _digest(result["files"]) != result["digest"]
                or target["image"] != result["image"]
            ):
                raise ValueError("invalid_result")
            _paths([args.source])
            data = result["files"][args.source]
            ws.validate({args.source: data})
            _save(
                folder,
                args.output,
                data.encode(),
                {
                    "target": target,
                    "run": result["run_id"],
                    "version": result["version"],
                    "source": args.source,
                },
                args.approve,
            )
            return
        # The port is local routing information, never included in the wire target.
        selection = select(
            {k: v for k, v in target.items() if k != "port"},
            folder,
            args.file,
            prompt,
            args.classification,
            args.max_tool_calls,
        )
        request = selection.model_dump()
        evidence = {
            **request,
            "target": target,
            "key": args.key,
            "root": folder.root if folder else None,
        }
        evidence["files"] = {k: sha256(v.encode()).hexdigest() for k, v in selection.files.items()}
        if not _review(evidence, args.approve):
            return
        res = (
            client.post("/workstation/runs", headers={"Idempotency-Key": args.key}, json=request)
            .raise_for_status()
            .json()
        )
        print(json.dumps({k: str(UUID(res[k])) for k in ("id", "session_id")}, sort_keys=True))
