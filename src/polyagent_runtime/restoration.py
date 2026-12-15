"""Restore one owner worktree to the parent, preserving the approved branch."""

import json
import os
import re
from uuid import UUID

from .handoff import _check, _clean, _destination, _git, _message, _one
from .publication import _create, _ref
from .storage import _digest


def _intent(key):
    _check(re.fullmatch("[a-f0-9]{64}", key), "invalid_operation")
    return "refs/polyagent/restore/" + key


def _exact(target):
    _clean(target)
    # The normal repository configuration can hide mode changes or ignored files.
    _check(
        not _git(
            target,
            "-c",
            "core.filemode=true",
            "status",
            "--porcelain=v1",
            "--ignored",
            "--untracked-files=all",
            "--ignore-submodules=none",
        ),
        "private_changes",
    )


def _files(target, current, other):
    # Re-read every affected path without clean filters or end-of-line conversion.
    changes = _git(
        target,
        "diff-tree",
        "--no-commit-id",
        "-r",
        "--raw",
        "-z",
        "--no-abbrev",
        "--no-renames",
        current,
        other,
    ).split(b"\0")[:-1]
    for meta, name in zip(changes[::2], changes[1::2], strict=True):
        mode, other_mode, blob, _, _ = meta.decode().removeprefix(":").split()
        regular = {"000000", "100644", "100755"}
        _check(mode in regular and other_mode in regular, "regular_files_only")
        path = target / name.decode()
        if mode == "000000":
            _check(not os.path.lexists(path), "path_occupied")
        else:
            _check(
                path.resolve() == path
                and path.is_file()
                and _one(target, "hash-object", "--no-filters", "--", name.decode()) == blob,
                "private_changes",
            )


def _identity(path):
    stat = path.stat()
    return {"path": str(path), "device": stat.st_dev, "inode": stat.st_ino}


def _plan(root, run):
    branch = "polyagent-" + str(UUID(run))
    target = root.parent / branch
    _clean(root)
    _destination(target, root, {"branch": branch})
    _exact(target)
    commit = _one(target, "rev-parse", "HEAD")
    ref = "refs/heads/" + branch
    parent = _one(root, "show", "-s", "--format=%P", commit)
    base_ref = _one(root, "symbolic-ref", "HEAD")
    _check(parent == _one(root, "rev-parse", "HEAD") and _ref(root, ref) == commit, "base_moved")
    _files(target, commit, parent)
    message = _one(root, "show", "-s", "--format=%B", commit)
    approval = message.split("Approval: ")[-1]
    _check(
        re.fullmatch("[a-f0-9]{64}", approval) and message == _message({"run": run}, approval),
        "unexpected_commit",
    )
    # The message identifies the candidate. The owner must inspect the actual reverse diff.
    item = {
        "operation": "restore_worktree",
        "root": _identity(root),
        "target": _identity(target),
        "run": run,
        "ref": ref,
        "base_ref": base_ref,
        "base": parent,
        "commit": commit,
        "reverse_diff": _git(
            root,
            "diff",
            "--no-color",
            "--no-ext-diff",
            "--no-textconv",
            "--binary",
            "--full-index",
            commit,
            parent,
            "--",
        ).decode(),
    }
    return {"review": item, "digest": _digest(item)}


def _status(root, run, key, oid):
    item = json.loads(_git(root, "cat-file", "blob", oid))
    target = root.parent / ("polyagent-" + str(UUID(run)))
    _check(
        item["run"] == run
        and _digest(item) == key
        and _identity(root) == item["root"]
        and _identity(target) == item["target"]
        and target.resolve() == target
        and _one(target, "rev-parse", "--path-format=absolute", "--git-common-dir")
        == str(root / ".git"),
        "invalid_restore",
    )
    _exact(target)
    current = _one(target, "rev-parse", "HEAD")
    preserved = _ref(root, item["ref"])
    state = "unknown"
    if preserved != item["commit"] or current not in (item["base"], item["commit"]):
        state = "moved"
    elif current == item["base"] and _one(target, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD":
        _files(target, current, item["commit"])
        state = "restored"
    return {
        "operation": key,
        "state": state,
        "current": current,
        "target": str(target),
        "preserved": preserved,
    }


def restore(root, run, approval):
    _check(str(UUID(run)) == run, "invalid_run")
    if approval:
        existing = _ref(root, _intent(approval))
        if existing:
            return _status(root, run, approval, existing)
    plan = _plan(root, run)
    if approval is None:
        return plan
    _check(plan["digest"] == approval, "approval_mismatch")
    item = plan["review"]
    oid = (
        _git(root, "hash-object", "-w", "--stdin", "--no-filters", data=json.dumps(item).encode())
        .decode()
        .strip()
    )
    _create(
        root,
        {item["ref"]: item["commit"], item["base_ref"]: item["base"]},
        {_intent(approval): oid},
    )
    _check(_plan(root, run) == plan, "restore_changed")
    target = root.parent / ("polyagent-" + run)
    _git(
        target,
        "switch",
        "--detach",
        "--no-overwrite-ignore",
        "--no-recurse-submodules",
        item["base"],
    )
    return _status(root, run, approval, oid)
