"""Strict operations on one session's text snapshot. Never resolve a path on the host."""

import base64
import json
import re
import tokenize
from difflib import unified_diff
from hashlib import sha256
from io import StringIO
from itertools import islice
from typing import Annotated, Literal
from urllib.parse import urlencode

from pydantic import BaseModel, ConfigDict, Field

from .executor import LAUNCHER_MIB, MIN_TERMINAL_MIB, ExecutionError, payload

POLICY = "offline-kvm-v1"
INLINE_OUTPUT_LIMIT = 1024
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
    """List file paths with an empty query or search file contents for a literal substring.

    Start at offset 0. Each page has up to five matches. For more, repeat the query
    with offset set to next. A null next ends the list.
    """

    query: str = Field(max_length=256)
    offset: int = Field(ge=0, le=262144)


class ReadFile(Arguments):
    """Read up to 2048 characters of a workspace file from a zero-based offset."""

    path: str
    offset: int = Field(ge=0, le=262144)


class ReadOutput(Arguments):
    """Read a page of a captured run_command output file by its original step and stream. Offsets count characters."""

    step: int = Field(ge=1, le=8)
    stream: Literal["stdout", "stderr"]
    offset: int = Field(ge=0, le=8191)
    length: int = Field(ge=1, le=2048)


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
    """Apply ordered changes atomically. Use before for one literal match. Replacements follow uniform LF or CRLF files.
    Use after for the new text or move destination. Use empty strings for unused fields."""

    changes: list[Change] = Field(min_length=1, max_length=16)


class Command(Arguments):
    """Run argv once in a fresh offline Linux VM with Python 3.11 and BusyBox.
    Copy the requested argv exactly. For an ordinary Python script use python SCRIPT.
    Only with wheels.lock use python-locked for approved wheels, python-build to hash build.out,
    or python-export NAME SCRIPT for an authorized synthetic artifact.
    NAME is a new flat .txt, .log, .png or .wav file up to 48 KiB. Other changes are discarded."""

    argv: list[str] = Field(min_length=1, max_length=64)


class Browser(Arguments):
    """Observe approved HTML in a fresh offline browser. Include every allowed path in files.
    Open tabs in order, select a zero-based tab, optionally visit one HTML path and go back.
    Use empty visit for no navigation and empty frame for the main page, else a unique child path."""

    files: list[str] = Field(min_length=1, max_length=16)
    tabs: list[str] = Field(
        min_length=1,
        max_length=4,
        description="Initial HTML paths in requested tab order. Copy full filenames from files. "
        "Exclude paths used only for navigation or child frames.",
    )
    tab: int = Field(ge=0, le=3, description="Index in tabs, starting at zero.")
    visit: str = Field(
        description="Destination HTML path for a subsequent navigation, otherwise empty."
    )
    back: bool
    frame: str


class PagedStep(Arguments):
    all_pages: bool = False


class ListStep(PagedStep):
    tool: Literal["workspace_list"]
    args: ListFiles


class ReadStep(PagedStep):
    tool: Literal["workspace_read"]
    args: ReadFile


class SymbolsStep(PagedStep):
    tool: Literal["workspace_symbols"]
    args: Symbols


class BrowserStep(Arguments):
    tool: Literal["workspace_browser"]
    args: Browser


class CommandStep(Arguments):
    tool: Literal["run_command"]
    args: Command


class OutputStep(Arguments):
    tool: Literal["read_output"]
    args: ReadOutput


RequiredStep = Annotated[
    ListStep | ReadStep | SymbolsStep | BrowserStep | CommandStep | OutputStep,
    Field(discriminator="tool"),
]


def ordered_steps(steps, browser, checks):
    """Check the caller's order before storing it. Runtime bindings still require review."""
    ordered = []
    commands = []
    for step in steps:
        item = step.model_dump()
        args = item["args"]
        if item.get("all_pages"):
            if args["offset"] != 0:
                raise WorkspaceError("invalid_arguments")
        else:
            item.pop("all_pages", None)
        encoded = json.dumps(args)
        if len(encoded) > 4096 or r"\u0000" in encoded:
            raise WorkspaceError("invalid_arguments")
        if SECRET.search(json.dumps(args, ensure_ascii=False)):
            raise WorkspaceError("sensitive_content")
        if item["tool"] == "workspace_browser":
            if not browser:
                raise WorkspaceError("browser_disabled")
            validate_navigation(args)
        elif item["tool"] == "run_command":
            payload({}, args["argv"])
            commands.append(args["argv"])
        elif item["tool"] == "read_output" and (
            args["step"] > len(ordered) or ordered[args["step"] - 1]["tool"] != "run_command"
        ):
            raise WorkspaceError("invalid_arguments")
        ordered.append(item)
    for check in checks:
        count = commands.count(check["argv"])
        if not count or count != check.get("executions", count):
            raise WorkspaceError("invalid_check")
    return ordered


def observed_step(tool, result):
    if tool == "run_command":
        return result["command"]["status"] == "exited"
    if tool == "workspace_browser":
        return result["command"]["status"] == "observed"
    return True


def validate_navigation(args):
    names = args["files"]
    pages = args["tabs"] + [args[key] for key in ("visit", "frame") if args[key]]
    if (
        len(set(names)) != len(names)
        or any(not name.endswith((".html", ".css", ".js", ".txt")) for name in names)
        or any(path not in names or not path.endswith(".html") for path in pages)
        or args["tab"] >= len(args["tabs"])
        or (args["back"] and not args["visit"])
    ):
        raise WorkspaceError("invalid_browser_target")


def browser_files(tree, args):
    validate_navigation(args)
    names = args["files"]
    if any(name not in tree for name in names):
        raise WorkspaceError("invalid_browser_target")
    return {name: tree[name] for name in names}


class Collect(Arguments):
    """Search approved static HTML for literal text in headings, paragraphs, list items and rows.
    Use 1 to 6 flat HTML names in pages. Start with the first and follow listed links only.
    Use empty download or the exact linked .txt or .log file to save in the owner's database."""

    pages: list[str] = Field(min_length=1, max_length=6)
    query: str
    download: str


class PrepareUpload(Arguments):
    """Prepare one text file for a separate human decision. Use the flat page name,
    flat .txt or .log filename, submit button ID, intended recipient alias and operation.
    This captures a local upload. It cannot establish delivery to the recipient."""

    page: str
    name: str
    target: str
    recipient: str
    operation: str


class Interact(Arguments):
    """Request one local action on a listed control in the immediately preceding observation.
    Copy reference and target ID exactly. Supply value for fill, select or a navigation key,
    else an empty string. Set expected to new accessibility text. Leave confirm empty unless
    an exact confirmation message was authorized. For prepare, use a listed submit control,
    value for the intended recipient alias and expected for the operation name. This only
    prepares an offline draft. Never enter credentials or claim delivery."""

    reference: str
    target: str
    verb: Literal["click", "fill", "select", "press", "scroll", "prepare"]
    value: str
    expected: str
    confirm: str


class FormField(Arguments):
    name: str = Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")
    value: str = Field(pattern=r"^[A-Za-z0-9가-힣 ._-]{1,80}$")


def form_body(fields):
    return urlencode([(field["name"], field["value"]) for field in fields]).encode("ascii")


class Element(Arguments):
    id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")
    type: Literal["button", "text", "textarea", "select-one", "checkbox", "submit"]
    fields: list[FormField] | None = Field(default=None, min_length=1, max_length=6)
    bounds: list[int] = Field(min_length=4, max_length=4)


def interaction(previous, command, args):
    """Rebuild the guest request from the latest observation, never from caller-selected state."""
    observed = command.get("observation", {})
    if (
        not args["reference"]
        or command.get("reference") != args["reference"]
        or command.get("status") != "observed"
        or not observed.get("document")
    ):
        raise WorkspaceError("stale_observation")
    targets = [item for item in observed["controls"] if item["id"] == args["target"]]
    if len(targets) != 1:
        raise WorkspaceError("invalid_control")
    kind = targets[0]["type"]
    verb, value = args["verb"], args["value"]
    draft = {}
    if verb == "prepare":
        nav = previous["args"]
        if (
            kind != "submit"
            or nav["files"] != nav["tabs"]
            or len(nav["files"]) != 1
            or nav["frame"]
            or nav["visit"]
            or len(observed["frames"]) != 1
            or observed["blocked"]
            or observed.get("aria_truncated", True)
            or not all(
                re.fullmatch("[a-z][a-z0-9_-]{0,31}", label) for label in (value, args["expected"])
            )
        ):
            raise WorkspaceError("invalid_control")
        fields = targets[0]["fields"]
        draft = {"fields": fields, "body_sha256": sha256(form_body(fields)).hexdigest()}
    if (
        (kind == "submit" and verb != "prepare")
        or not args["expected"].strip()
        or len(args["expected"]) > 128
        or len(args["confirm"]) > 128
        or len(value) > 256
        or (args["confirm"] and (verb != "click" or len(observed["frames"]) != 1))
        or (verb in ("click", "scroll") and value)
        or (verb == "click" and kind not in ("button", "checkbox"))
        or (verb == "select" and kind != "select-one")
        or (verb == "fill" and kind not in ("text", "textarea"))
        or (
            verb == "press"
            and (
                kind not in ("text", "textarea", "select-one")
                or value not in ("ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End")
            )
        )
    ):
        raise WorkspaceError("invalid_control")
    return {
        **previous["args"],
        "action": {
            **args,
            **draft,
            "type": kind,
            "bounds": targets[0]["bounds"],
            "document": observed["document"],
            "screen": command["screen_sha256"],
            "observation_id": previous["id"],
        },
    }


class Observation(Arguments):
    document: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    controls: list[Element] | None = Field(default=None, max_length=8)
    effect: Literal["stale", "matched", "unverified", "prepared"] | None = None
    post_sha256: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    dialog: Literal["none", "accepted", "dismissed", "multiple"] | None = None
    version: Literal["160.0.8195.19"]
    tabs: list[str] = Field(min_length=1, max_length=4)
    frames: list[str] = Field(min_length=1, max_length=12)
    aria: str = Field(max_length=2000)
    messages: list[str] = Field(max_length=8)
    requests: list[str] = Field(max_length=8)
    blocked: int = Field(ge=0, lt=2**31)
    truncated: bool
    aria_truncated: bool | None = None
    jpeg: str = Field(max_length=87384)


def browser_receipt(command, args, call_id):
    """Project the untrusted reply onto the approved navigation. Keep pixels off the model wire."""
    result = {k: command[k] for k in ("input_sha256", "image", "status")}
    if command["status"] in ("timeout", "browser_error"):
        return result
    try:
        if command["status"] != "observed":
            raise ValueError()
        page = Observation.model_validate(command.get("observation"))
        screen = base64.b64decode(page.jpeg, validate=True)
        tabs = list(args["tabs"])
        if args["visit"] and not args["back"]:
            tabs[args["tab"]] = args["visit"]
        if (
            (page.aria_truncated and not page.truncated)
            or page.tabs != tabs
            or page.frames[0] != tabs[args["tab"]]
            or any(name not in args["files"] or not name.endswith(".html") for name in page.frames)
            or (args["frame"] and page.frames[1:].count(args["frame"]) != 1)
            or any(len(line) > 100 for line in page.requests + page.messages)
            or not 4 < len(screen) <= 65536
            or not screen.startswith(b"\xff\xd8\xff")
            or not screen.endswith(b"\xff\xd9")
        ):
            raise ValueError()
        action = args.get("action")
        if (page.document is None) != (page.controls is None):
            raise ValueError()
        for control in page.controls or ():
            if (control.type == "submit") != bool(control.fields):
                raise ValueError()
            if control.fields and (
                len({field.name for field in control.fields}) != len(control.fields)
                or any(not field.value.strip() for field in control.fields)
            ):
                raise ValueError()
        if (page.effect == "prepared") != (page.post_sha256 is not None):
            raise ValueError()
        if action is None:
            if page.effect is not None or page.dialog is not None:
                raise ValueError()
            if page.controls:
                result["reference"] = call_id
        elif (
            not page.document
            or not page.effect
            or (page.effect == "stale") != (page.dialog is None)
            or page.effect == "prepared"
            and (
                action["verb"] != "prepare"
                or page.post_sha256 != action["body_sha256"]
                or page.post_sha256 != sha256(form_body(action["fields"])).hexdigest()
                or page.dialog != "none"
                or page.blocked
                or len(page.frames) != 1
                or page.requests != ["local " + tabs[0], "intercepted POST /submit"]
                or [c.model_dump() for c in page.controls if c.id == action["target"]]
                != [
                    {
                        "id": action["target"],
                        "type": "submit",
                        "fields": action["fields"],
                        "bounds": action["bounds"],
                    }
                ]
                or page.document != action["document"]
                or page.aria_truncated is not False
            )
            or page.effect == "matched"
            and (
                action["verb"] == "prepare"
                or action["expected"] not in page.aria
                or page.dialog != ("accepted" if action["confirm"] else "none")
            )
        ):
            raise ValueError()
        detail = page.model_dump(exclude={"jpeg"}, exclude_none=True)
        raw = json.dumps(detail, ensure_ascii=False)
        if "\\u0000" in raw or len(raw.encode()) > 16384 or len(raw) > 6550:
            raise ValueError()
        if SECRET.search(raw):
            return {**result, "status": "withheld"}
        return {
            **result,
            "observation": detail,
            "screen": page.jpeg,
            "screen_sha256": sha256(screen).hexdigest(),
            "screen_bytes": len(screen),
        }
    except ValueError:
        raise WorkspaceError("invalid_receipt") from None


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
    action: Literal["write", "resize", "cpu", "memory", "interrupt", "stop", "cell", "close"]
    millicpus: int | None = Field(default=None, ge=500, le=1000)
    memory_mib: int | None = Field(default=None, ge=MIN_TERMINAL_MIB, le=LAUNCHER_MIB)
    parent: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    target: str | None = Field(default=None, pattern="^[a-f0-9]{32}$")
    file: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-]{1,64}\.(txt|png)$")
    text: str | None = Field(default=None, min_length=1, max_length=512)
    rows: int | None = Field(default=None, ge=1, le=500)
    columns: int | None = Field(default=None, ge=1, le=500)

    def message(self):
        body = self.model_dump(exclude_none=True)
        fields = set(body) - {"id", "call_id", "generation", "action"}
        required = {
            "write": {"text"},
            "resize": {"rows", "columns"},
            "cpu": {"millicpus"},
            "memory": {"memory_mib"},
        }.get(self.action, set())
        if self.action == "cell":
            required = {"text", "parent"}
            if self.file:
                required.add("file")
        elif self.action == "close":
            required = {"parent"}
        elif self.action == "interrupt" and self.target:
            required = {"target"}
        if (
            fields != required
            or self.text
            and ("\0" in self.text or len(self.text.encode()) > 512 or SECRET.search(self.text))
        ):
            raise WorkspaceError("invalid_control")
        return body


class CellReply(Arguments):
    status: Literal["returned", "error", "interrupted", "memory_error", "artifact_error"]
    stdout: str = Field(max_length=1024)
    stderr: str = Field(max_length=1024)
    truncated: bool
    error: str | None = Field(default=None, pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
    data: str | None = Field(default=None, max_length=5464)


def cell_output(encoded, file):
    """The interpreter is untrusted. Never run its reply or open a host path."""
    try:
        if not isinstance(encoded, str) or len(encoded) > 27308:
            raise ValueError()
        packet = base64.b64decode(encoded, validate=True)
        if len(packet) > 20 * 1024:
            raise ValueError()
        reply = CellReply.model_validate_json(packet)
        if (reply.status == "error") != bool(reply.error):
            raise ValueError()
        if (reply.data is not None) != (file is not None and reply.status == "returned"):
            raise ValueError()
        result = reply.model_dump(exclude_none=True, exclude={"data"})
        text = "\n".join((reply.stdout, reply.stderr, reply.error or ""))
        if reply.data is not None:
            raw = base64.b64decode(reply.data, validate=True)
            if not 0 < len(raw) <= 4096:
                raise ValueError()
            if file.endswith(".png"):
                if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
                    raise ValueError()
                text += "\n" + raw.decode("utf-8", "replace").replace("\x00", "")
            else:
                text += "\n" + raw.decode("utf-8")
            result["artifact"] = {
                "name": file,
                "base64": reply.data,
                "bytes": len(raw),
                "sha256": sha256(raw).hexdigest(),
            }
        if "\x00" in text or SECRET.search(text):
            return {"status": "withheld"}
        return result
    except (ValueError, RecursionError):
        return {"status": "invalid_reply"}


class Repair(Arguments):
    """The owner identifies one source file and a reproducible symptom, never a fix."""

    path: str = Field(min_length=1, max_length=256)
    failure_stdout: str | None = Field(default=None, min_length=1, max_length=INLINE_OUTPUT_LIMIT)
    failure_stderr: str | None = Field(default=None, min_length=1, max_length=INLINE_OUTPUT_LIMIT)

    def requirement(self, check):
        """Pin only the digest. A Python error must be the specified test's own assertion."""
        if (self.failure_stdout is None) == (self.failure_stderr is None):
            raise WorkspaceError("invalid_check")
        symptom = self.failure_stdout or self.failure_stderr
        if (
            not symptom.strip()
            or "\ufffd" in symptom
            or "\x00" in symptom
            or SECRET.search(symptom)
        ):
            raise WorkspaceError("invalid_check")
        if self.failure_stderr:
            if len(check.argv) < 2 or not re.fullmatch(
                r"Traceback \(most recent call last\):\n"
                rf'  File "/work/{re.escape(check.argv[1])}", line [1-9][0-9]*, in <module>\n'
                r"(?:    [^\n]*\n)*AssertionError(?:: [^\n]*)?\n",
                symptom,
            ):
                raise WorkspaceError("invalid_check")
        elif symptom == check.expected_stdout:
            raise WorkspaceError("invalid_check")
        return {
            "path": self.path,
            "stream": "stderr" if self.failure_stderr else "stdout",
            "failure_sha256": _hash(symptom),
        }


def reproduced(repair, command):
    """An unexpected exit alone is not a diagnosis. Require the exact complete observation."""
    stream = repair["stream"]
    assertion = stream == "stderr"
    return (
        command.get("status") == "exited"
        and type(command.get("code")) is int
        and command["code"] in ((1,) if assertion else (0, 1))
        and command.get("stdout" if assertion else "stderr") == ""
        and not command.get("output_withheld")
        and command.get("stdout_truncated") is False
        and command.get("stderr_truncated") is False
        and _hash(command.get(stream)) == repair["failure_sha256"]
    )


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
            if self.argv[0] not in ("python-build", "python-export"):
                raise WorkspaceError("invalid_check")
            item["artifact_sha256"] = self.expected_artifact_sha256
        return item


class RequiredCheck(Check):
    """An optional exact number of separately approved runs per revision."""

    executions: int | None = Field(default=None, ge=1)

    def requirement(self):
        item = super().requirement()
        if self.executions is not None:
            item["executions"] = self.executions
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
    if "export_stdout_sha256" in command:
        return "passed" if command["export_stdout_sha256"] == expected else "wrong_output"
    if not isinstance(command.get("stdout"), str) or not command["stdout"]:
        return "empty_output"
    return "passed" if _hash(command["stdout"]) == expected else "wrong_output"


TOOLS = {
    "workspace_list": ListFiles,
    "workspace_read": ReadFile,
    "workspace_symbols": Symbols,
    "workspace_patch": Patch,
    "run_command": Command,
    "read_output": ReadOutput,
    "open_terminal": Terminal,
    "workspace_browser": Browser,
    "workspace_collect": Collect,
    "workspace_upload": PrepareUpload,
    "workspace_interact": Interact,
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


def _align(change, text):
    # A mixed file has no single convention. Never redirect a literal match
    # to a different occurrence or rewrite unrelated bytes.
    if change["kind"] != "replace" or "\n" not in text:
        return change
    crlf = text.count("\r\n")
    if crlf != text.count("\r") or (crlf and crlf != text.count("\n")):
        return change
    eol = "\r\n" if crlf else "\n"
    return {**change, **{k: re.sub(r"\r?\n", eol, change[k]) for k in ("before", "after")}}


def prepare_patch(tree, changes, *, align=True):
    updated = dict(tree)
    applied = []
    for change in changes:
        if align:
            change = _align(change, updated.get(change["path"], ""))
        _change(updated, change)
        validate(updated)
        applied.append(change)
    diff = compare(tree, updated)
    if not diff:
        raise WorkspaceError("empty_patch")
    return updated, diff, applied


def preview(tree, changes):
    """Replay literal edits, including Git handoffs approved before line alignment."""
    updated, diff, _ = prepare_patch(tree, changes, align=False)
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


def output_files(command, step, *, include_inline=False):
    """The immutable receipt is the backing store for each virtual file."""
    if command.get("output_withheld"):
        return {}
    files = {}
    for stream in ("stdout", "stderr"):
        text = command.get(stream)
        if isinstance(text, str) and text and (include_inline or len(text) > INLINE_OUTPUT_LIMIT):
            files[stream] = {
                "step": step,
                "stream": stream,
                "characters": len(text),
                "sha256": _hash(text),
                "capture_truncated": command.get(stream + "_truncated"),
            }
    return files


def content(result):
    """Preserve the receipt. Bound only the copy sent to the model."""
    summary = dict(result)
    if "command" in result:
        command = dict(result["command"])
        for key in ("stdout", "stderr"):
            text = command.get(key, "")
            if len(text) > INLINE_OUTPUT_LIMIT:
                marker = "..."
                if key in result.get("output_files", {}):
                    marker = (
                        f"[characters 512 through {len(text) - 513} omitted. "
                        "Use read_output for this range if available.]"
                    )
                command[key] = text[:512] + "\n" + marker + "\n" + text[-512:]
                command[key + "_truncated"] = True
        summary["command"] = command
    data = json.dumps(summary, ensure_ascii=False)
    if SECRET.search(data):
        raise WorkspaceError("sensitive_content")
    return data
