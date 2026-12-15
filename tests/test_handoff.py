"""Owner approvals and Git effects in local, disposable repositories."""

import json
import os
import subprocess
from uuid import uuid4

import pytest

from polyagent_runtime.git_snapshot import SnapshotError, prepare
from polyagent_runtime.handoff import _apply, plan
from polyagent_runtime.storage import _digest


def git(path, *args):
    return subprocess.check_output(["git", *args], cwd=path).decode().strip()


def setup(tmp_path, fmt="sha1"):
    root = tmp_path / "owner"
    root.mkdir()
    git(root, "init", "-q", "--object-format=" + fmt)
    git(root, "config", "user.name", "Owner")
    git(root, "config", "user.email", "owner@example.invalid")
    (root / "old").write_text("original\n")
    (root / "script").write_text("first\n")
    (root / "script").chmod(0o755)
    (root / "untouched").write_text("not imported\n")
    (root / "link").symlink_to("untouched")
    git(root, "add", ".")
    git(root, "update-index", "--chmod=+x", "script")
    git(root, "commit", "-qm", "baseline")
    base = git(root, "rev-parse", "HEAD")
    initial = json.loads(prepare(root, base, ["script", "old"], 0))
    initial.update(version=1)
    files = {"script": "second\n", "lib/result.txt": "hello\n"}
    run = {
        "files": files,
        "edits": [
            [
                edit("replace", "script", "first", "second"),
                edit("delete", "old"),
                edit("create", "lib/result.txt", after="hello\n"),
            ]
        ],
        "digest": _digest(files),
        "run_status": "succeeded",
        "session_id": str(uuid4()),
        "run_id": str(uuid4()),
        "version": 2,
    }
    return root, base, initial, run


@pytest.mark.parametrize("fmt", ["sha1", "sha256"])
def test_approve_reconcile_and_preserve(tmp_path, fmt):
    root, base, initial, run = setup(tmp_path, fmt)
    proposal = plan(root, run, initial)
    target = tmp_path / proposal["review"]["branch"]
    assert not target.exists()
    assert git(root, "rev-parse", "HEAD") == base
    assert git(root, "status", "--porcelain") == ""
    with pytest.raises(SnapshotError, match="approval_mismatch"):
        _apply(proposal, "wrong")
    assert not target.exists()
    result = _apply(proposal, proposal["digest"])
    commit = result["commit"]
    assert not result["reconciled"] and git(target, "rev-parse", "HEAD^") == base
    assert git(target, "rev-parse", "HEAD^{tree}") == proposal["review"]["tree"]
    assert git(root, "rev-parse", "HEAD") == base and not git(root, "status", "--porcelain")
    assert (root / "old").read_text() == "original\n"
    assert (target / "lib/result.txt").read_text() == "hello\n"
    assert (target / "untouched").read_text() == "not imported\n"
    assert (target / "link").is_symlink() and not (target / "old").exists()
    assert os.access(target / "script", os.X_OK)
    after_loss = _apply(plan(root, run, initial), proposal["digest"])
    assert after_loss["reconciled"] and after_loss["commit"] == commit
    (target / "script").write_text("local changes\n")
    with pytest.raises(SnapshotError, match="dirty_checkout"):
        _apply(proposal, proposal["digest"])
    assert (target / "script").read_text() == "local changes\n"


@pytest.mark.parametrize(
    "name", ["link", "link/evil", "SCRIPT", "untouched", "hooks/pre-commit", "AGENTS.md", "a/../x"]
)
def test_unselected_or_protected(tmp_path, name):
    root, base, initial, run = setup(tmp_path)
    run["files"][name] = "attack"
    run["edits"][0].append(edit("create", name, after="attack"))
    run["digest"] = _digest(run["files"])
    with pytest.raises(ValueError):
        plan(root, run, initial)
    assert git(root, "rev-parse", "HEAD") == base
    assert (root / "untouched").read_text() == "not imported\n"


def test_changed_since_review_and_local_hooks(tmp_path):
    root, base, initial, run = setup(tmp_path)
    proposal = plan(root, run, initial)
    (root / "untracked").write_text("user data")
    with pytest.raises(SnapshotError, match="dirty_checkout"):
        _apply(proposal, proposal["digest"])
    git(root, "add", "untracked")
    with pytest.raises(SnapshotError, match="dirty_checkout"):
        plan(root, run, initial)
    git(root, "commit", "-qm", "separate")
    with pytest.raises(SnapshotError, match="base_moved"):
        _apply(proposal, proposal["digest"])
    assert (root / "untracked").read_text() == "user data"
    assert git(root, "rev-parse", "HEAD^") == base


def test_refused_by_hook_no_second_commit(tmp_path):
    root, base, initial, run = setup(tmp_path)
    proposal = plan(root, run, initial)
    hook = root / ".git/hooks/pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    with pytest.raises(subprocess.CalledProcessError):
        _apply(proposal, proposal["digest"])
    target = tmp_path / proposal["review"]["branch"]
    assert git(root, "rev-parse", "HEAD") == git(target, "rev-parse", "HEAD") == base
    with pytest.raises(SnapshotError):
        _apply(proposal, proposal["digest"])


def test_move_and_recreate_different_modes(tmp_path):
    root, base, initial, run = setup(tmp_path)
    run["edits"] = [
        [edit("move", "script", after="bin/task")],
        [edit("replace", "bin/task", "first", "updated"), edit("create", "script", after="new\n")],
    ]
    run["files"] = {"script": "new\n", "bin/task": "updated\n", "old": "original\n"}
    run["digest"] = _digest(run["files"])
    proposal = plan(root, run, initial)
    result = _apply(proposal, proposal["digest"])
    listing = git(root, "ls-tree", "-r", result["commit"])
    modes = {r.split("\t")[1]: r[:6] for r in listing.splitlines()}
    assert modes["bin/task"] == "100755"
    assert modes["script"] == "100644"
    assert proposal["review"]["changes"]["bin/task"]["origin"] == "script"
    assert git(root, "rev-parse", "HEAD") == base


def edit(kind, path, before="", after=""):
    return {"kind": kind, "path": path, "before": before, "after": after}


@pytest.mark.parametrize("wrong", ["tree", "message", "parent"])
def test_wrong_receipt(tmp_path, wrong):
    root, base, initial, run = setup(tmp_path)
    proposal = plan(root, run, initial)
    target = tmp_path / proposal["review"]["branch"]
    git(root, "worktree", "add", "-b", target.name, str(target), base)
    message = (
        "Apply reviewed runtime changes for "
        + run["run_id"]
        + "\n\nApproval: "
        + proposal["digest"]
    )
    if wrong != "tree":
        git(target, "rm", "old")
        (target / "lib").mkdir()
        for name, data in run["files"].items():
            (target / name).write_text(data)
        git(target, "add", ".")
    if wrong == "parent":
        git(target, "commit", "-qm", "another")
    git(target, "commit", "-q", "--allow-empty", "-m", "other" if wrong == "message" else message)
    head = git(target, "rev-parse", "HEAD")
    with pytest.raises(SnapshotError, match="unexpected_commit"):
        _apply(proposal, proposal["digest"])
    assert git(target, "rev-parse", "HEAD") == head
