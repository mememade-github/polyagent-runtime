"""Strict operations on one session's text snapshot. Never resolve a path on the host."""

import json
import re
from difflib import unified_diff
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .executor import ExecutionError, payload

POLICY = "offline-kvm-v1"
PROTECTED = {
    "agents.md",
    "claude.md",
    "gemini.md",
    "copilot-instructions.md",
    "config.toml",
    "wheels.lock",
}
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
    Use python-locked with wheels.lock for approved wheels, or python-build to hash build.out.
    Files start at the approved revision. Changes inside the VM are discarded."""

    argv: list[str] = Field(min_length=1, max_length=64)


class Check(Command):
    """Owner-supplied exact text observation for one required argument vector."""

    expected_stdout: str = Field(min_length=1, max_length=8192)

    expected_artifact_sha256: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")

    def requirement(self):
        payload({}, self.argv)
        if len(json.dumps({"argv": self.argv})) > 4096:
            raise WorkspaceError("invalid_check")
        data = self.expected_stdout.encode()
        if len(data) > 8192 or "\x00" in self.expected_stdout or "\ufffd" in self.expected_stdout:
            raise WorkspaceError("invalid_check")
        if SECRET.search(self.expected_stdout) or any(SECRET.search(part) for part in self.argv):
            raise WorkspaceError("sensitive_content")
        item = {"argv": self.argv, "stdout_sha256": sha256(data).hexdigest()}
        if self.expected_artifact_sha256 is not None:
            if self.argv[0] != "python-build":
                raise WorkspaceError("invalid_check")
            item["artifact_sha256"] = self.expected_artifact_sha256
        return item


def assess(expected, command):
    """Compare the captured observation outside the guest. Never trust test prose."""
    if command["status"] != "exited":
        return command["status"]
    if type(command.get("code")) is not int or command["code"] != 0:
        return "nonzero_exit"
    if command.get("output_withheld"):
        return "output_withheld"
    if command.get("stdout_truncated") is not False or command.get("stderr_truncated") is not False:
        return "truncated"
    if not isinstance(command.get("stdout"), str) or not command["stdout"]:
        return "empty_output"
    return "passed" if _hash(command["stdout"]) == expected else "wrong_output"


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
