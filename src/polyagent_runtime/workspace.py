"""Strict operations on one session's text snapshot. Never resolve a path on the host."""

import json
import re
import tokenize
from difflib import unified_diff
from hashlib import sha256
from io import StringIO
from itertools import islice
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


class Symbols(Arguments):
    """Locate Python class and function declarations by file, five per page."""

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


class Terminal(Command):
    """Start an interactive program in a fresh offline VM for up to 90 seconds.
    The operator controls the terminal. Only the outcome returns to the model."""

    rows: int = Field(ge=1, le=500)
    columns: int = Field(ge=1, le=500)


class Preview(Arguments):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    call_id: str = Field(min_length=1, max_length=64)
    generation: int = Field(ge=1, lt=2**63)
    viewer: str = Field(pattern=r"^[\w.-]{1,64}$")
    port: int = Field(ge=1024, le=65535)
    seconds: int = Field(ge=1, le=90)


class Control(Arguments):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    call_id: str = Field(min_length=1, max_length=64)
    generation: int = Field(ge=1, lt=2**63)
    action: Literal["write", "resize", "interrupt", "stop"]
    text: str | None = Field(default=None, min_length=1, max_length=512)
    rows: int | None = Field(default=None, ge=1, le=500)
    columns: int | None = Field(default=None, ge=1, le=500)

    def message(self):
        body = self.model_dump(exclude_none=True)
        fields = set(body) - {"id", "call_id", "generation", "action"}
        required = {"write": {"text"}, "resize": {"rows", "columns"}}.get(self.action, set())
        if (
            fields != required
            or self.text
            and ("\0" in self.text or len(self.text.encode()) > 512 or SECRET.search(self.text))
        ):
            raise WorkspaceError("invalid_control")
        return body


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
    "workspace_symbols": Symbols,
    "workspace_patch": Patch,
    "run_command": Command,
    "open_terminal": Terminal,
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
    diff = compare(tree, updated)
    if not diff:
        raise WorkspaceError("empty_patch")
    return updated, diff


def compare(tree, updated):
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
    return diff


def _symbols(text, offset):
    """Lexical Python declarations, including nested functions. Never load the module."""
    hits = []
    declaration = None
    try:
        for token in tokenize.generate_tokens(StringIO(text, newline=None).readline):
            if token.type != tokenize.NAME:
                declaration = None
                continue
            if declaration:
                if offset:
                    offset -= 1
                elif len(hits) == 5:
                    return hits, True
                else:
                    hits.append(
                        {
                            "kind": declaration,
                            "name": token.string[:128],
                            "line": token.start[0],
                            "line_sha256": _hash(token.line.rstrip("\n")),
                        }
                    )
            declaration = token.string if token.string in ("def", "class") else None
    except (tokenize.TokenError, SyntaxError, UnicodeError):
        raise WorkspaceError("invalid_python_tokens") from None
    return hits, False


def observe(tree, name, args):
    offset = args["offset"]
    if name == "workspace_symbols":
        text = tree.get(args["path"])
        if text is None or not args["path"].endswith(".py"):
            raise WorkspaceError("range_unavailable")
        symbols, more = _symbols(text, offset)
        return {
            "sha256": _hash(text),
            "symbols": symbols,
            "next": offset + len(symbols) if more else None,
        }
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
    hits = list(islice(_search(tree, args["query"]), offset, offset + 6))
    return {"matches": hits[:5], "next": offset + 5 if len(hits) > 5 else None}


def _search(tree, query):
    for path in sorted(tree):
        digest = _hash(tree[path])
        if not query:
            yield {"path": path, "sha256": digest}
            continue
        for n, line in enumerate(StringIO(tree[path], newline=None), 1):
            line = line.rstrip("\n")
            if query in line:
                yield {
                    "path": path,
                    "line": n,
                    "text": line[:160],
                    "line_sha256": _hash(line),
                    "sha256": digest,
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
