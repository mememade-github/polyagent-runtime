"""Strict operations on one session's text snapshot. Never resolve a path on the host."""

import json
import re
from difflib import unified_diff
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .executor import ExecutionError, payload

POLICY = "offline-kvm-v1"
PROTECTED = {"agents.md", "claude.md", "gemini.md", "copilot-instructions.md", "config.toml"}
SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-|gh[pousr]_|github_pat_)[\w-]{20,}|"
    r"""(?:api[_-]?key|access[_-]?token|password)["']?\s*[:=]\s*\S+|\bBearer\s+\S+""",
    re.IGNORECASE,
)


class WorkspaceError(ValueError):
    pass


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ListFiles(Arguments):
    """List session files or search for a literal substring. Use an empty query to list."""

    query: str = Field(max_length=256)
    offset: int = Field(ge=0, le=262144)


class ReadFile(Arguments):
    """Read up to 2048 characters of a workspace file from a zero-based offset."""

    path: str
    offset: int = Field(ge=0, le=262144)


class Change(Arguments):
    kind: Literal["create", "replace", "move", "delete"]
    path: str
    before: str
    after: str


class Patch(Arguments):
    """Apply ordered changes atomically. Use before only for unique literal replacement.
    Use after for the new text or move destination. Use empty strings for unused fields."""

    changes: list[Change] = Field(min_length=1, max_length=16)


class Command(Arguments):
    """Run argv once in a fresh offline Linux VM with Python 3.11 and BusyBox.
    Files start at the approved revision. Changes inside the VM are discarded."""

    argv: list[str] = Field(min_length=1, max_length=64)


TOOLS = {
    "workspace_list": ListFiles,
    "workspace_read": ReadFile,
    "workspace_patch": Patch,
    "run_command": Command,
}


def validate(files):
    try:
        payload(files, ["true"])
    except ExecutionError as exc:
        raise WorkspaceError("invalid_workspace") from exc
    for name, data in files.items():
        if SECRET.search(name) or SECRET.search(data):
            raise WorkspaceError("sensitive_content")
        parts = name.split("/")
        if any("/".join(parts[:i]) in files for i in range(1, len(parts))):
            raise WorkspaceError("path_conflict")


def _change(tree, change):
    kind, name = change["kind"], change["path"]
    before, after = change["before"], change["after"]
    targets = (name, after) if kind == "move" else (name,)
    if any(part.lower() in PROTECTED for target in targets for part in target.split("/")):
        raise WorkspaceError("protected_path")
    if kind != "replace" and before:
        raise WorkspaceError("invalid_change")
    if kind == "create" and name not in tree:
        tree[name] = after
        return
    if name in tree:
        if kind == "replace" and before:
            start = tree[name].find(before)
            if start >= 0 and tree[name].find(before, start + 1) == -1:
                tree[name] = tree[name].replace(before, after, 1)
                return
        if kind == "move" and after not in tree:
            tree[after] = tree.pop(name)
            return
        if kind == "delete" and not after:
            del tree[name]
            return
    raise WorkspaceError("patch_conflict")


def _hash(value):
    return None if value is None else sha256(value.encode()).hexdigest()


def preview(tree, changes):
    updated = dict(tree)
    for change in changes:
        _change(updated, change)
        validate(updated)
    diff = {}
    for path in sorted(tree.keys() | updated.keys()):
        old, new = tree.get(path), updated.get(path)
        if old != new:
            lines = unified_diff(
                (old or "").splitlines(True),
                (new or "").splitlines(True),
                fromfile=path if old is not None else "/dev/null",
                tofile=path if new is not None else "/dev/null",
            )
            diff[path] = {"before": _hash(old), "after": _hash(new), "diff": list(lines)}
    if not diff:
        raise WorkspaceError("empty_patch")
    return updated, diff


def observe(tree, name, args):
    offset = args["offset"]
    if name == "workspace_read":
        text = tree.get(args["path"])
        if text is None or offset > len(text):
            raise WorkspaceError("range_unavailable")
        end = min(len(text), offset + 2048)
        return {
            "text": text[offset:end],
            "sha256": _hash(text),
            "next": end if end < len(text) else None,
        }
    query = args["query"]
    hits = []
    for path in sorted(tree):
        if not query:
            hits.append({"path": path, "sha256": _hash(tree[path])})
        else:
            for n, line in enumerate(tree[path].splitlines(), 1):
                if query in line:
                    hits.append({"path": path, "line": n, "text": line[:160]})
        if len(hits) > offset + 5:
            break
    return {
        "matches": hits[offset : offset + 5],
        "next": offset + 5 if len(hits) > offset + 5 else None,
    }


def content(result):
    """Preserve the receipt. Bound only the copy sent to the model."""
    summary = dict(result)
    if "command" in result:
        command = dict(result["command"])
        for key in ("stdout", "stderr"):
            if len(command.get(key, "")) > 1024:
                command[key] = command[key][:512] + "\n...\n" + command[key][-512:]
                command[key + "_truncated"] = True
        summary["command"] = command
    data = json.dumps(summary, ensure_ascii=False)
    if SECRET.search(data):
        raise WorkspaceError("sensitive_content")
    return data
