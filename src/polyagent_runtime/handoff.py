"""Take a terminal Git-backed run into a new, owner-approved local worktree."""

import json
import os
import subprocess
import tempfile
from pathlib import Path
from uuid import UUID

import httpx

from . import workspace as ws
from .git_snapshot import GitSource, SnapshotError, _paths, prepare
from .storage import _digest


def _check(ok, code):
    if not ok:
        raise SnapshotError(code)


def _git(root, *args, env=None, data=b""):
    return subprocess.check_output(
        [
            "git",
            "--no-pager",
            "--literal-pathspecs",
            "--no-replace-objects",
            "--no-lazy-fetch",
            "-c",
            "protocol.allow=never",
            "-c",
            "core.fsmonitor=false",
            *args,
        ],
        cwd=root,
        stderr=subprocess.DEVNULL,
        input=data,
        timeout=30,
        env={
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(Path.home()),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0",
            **(env or {}),
        },
    )


def _one(root, *args):
    return _git(root, *args).decode().rstrip("\n")


def _clean(root):
    _check(_one(root, "rev-parse", "--show-toplevel") == str(root), "wrong_checkout")
    _check(
        not _git(
            root, "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"
        ),
        "dirty_checkout",
    )
    # The real index can consider different bytes clean when size and timestamps match.
    # Compare against a fresh index as well. Never refresh or replace the owner's index.
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": tmp + "/index"}
        _git(root, "read-tree", "HEAD", env=env)
        _check(
            not _git(
                root,
                "-c",
                "core.filemode=true",
                "status",
                "--porcelain=v1",
                "--untracked-files=all",
                "--ignore-submodules=none",
                env=env,
            ),
            "dirty_checkout",
        )
    _check(
        all(
            item.startswith(b"H ")
            for item in _git(root, "ls-files", "-v", "-z").split(b"\0")
            if item
        ),
        "hidden_index_entries",
    )


def _materialize(root, commit, changes, env):
    # The index is either disposable or belongs to a new --no-checkout worktree.
    _git(root, "read-tree", commit, env=env)
    for name, change in changes.items():
        if change["after"] is None:
            _git(root, "update-index", "--force-remove", "--", name, env=env)
        else:
            oid = (
                _git(
                    root,
                    "hash-object",
                    "-w",
                    "--stdin",
                    "--no-filters",
                    data=change["after"].encode(),
                    env=env,
                )
                .decode()
                .strip()
            )
            _git(root, "update-index", "--add", "--cacheinfo", change["mode"], oid, name, env=env)
    return _git(root, "write-tree", env=env).decode().strip()


def _lineage(initial, edits, final):
    origins = {name: name for name in initial}
    files = initial
    for patch in edits:
        files, _ = ws.preview(files, patch)
        for change in patch:
            name = change["path"]
            if change["kind"] == "move":
                origins[change["after"]] = origins.pop(name)
            elif change["kind"] == "delete":
                origins.pop(name)
            elif change["kind"] == "create":
                origins[name] = None
    _check(files == final, "patch_mismatch")
    return origins


def _changes(root, source, initial, final, origins):
    ws.validate(final)
    _paths(final)
    # The imported projection need not include every path. Treat all unselected
    # paths as occupied, including directory prefixes and case variants.
    baseline = {}
    for entry in _git(root, "ls-tree", "-rz", source.commit).split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        baseline[path.decode()] = meta.split()[0].decode()
    paths = {}
    for name in baseline.keys() | final.keys():
        parts = name.split("/")
        for i in range(1, len(parts) + 1):
            prefix = "/".join(parts[:i])
            _check(paths.setdefault(prefix.casefold(), prefix) == prefix, "ambiguous_path")
    result = {}
    for name in sorted(initial.keys() | final.keys()):
        original = origins.get(name)
        if initial.get(name) == final.get(name) and original == name:
            continue
        parts = name.lower().split("/")
        _check(
            not set(parts).intersection(
                ws.PROTECTED
                | {"hooks", "jenkinsfile", "azure-pipelines.yml", "bitbucket-pipelines.yml"}
            )
            and not any(p.endswith(".") for p in parts),
            "protected_path",
        )
        if name not in initial:
            _check(
                not any(
                    n == name or n.startswith(name + "/") or name.startswith(n + "/")
                    for n in baseline
                ),
                "path_occupied",
            )
        mode = baseline[original] if original is not None else "100644"
        _check(mode in ("100644", "100755"), "regular_files_only")
        attributes = _git(
            root,
            "check-attr",
            "-z",
            "--cached",
            "filter",
            "working-tree-encoding",
            "ident",
            "--",
            name,
        ).split(b"\0")[2::3]
        _check(
            len(attributes) == 3 and all(v in (b"unspecified", b"unset") for v in attributes),
            "conversion_enabled",
        )
        result[name] = {
            "mode": mode if name in final else None,
            "previous_mode": baseline.get(name),
            "origin": original,
            "before": initial.get(name),
            "after": final.get(name),
        }
    _check(result, "no_changes")
    return result


def plan(repository, run, initial):
    _check(
        run["run_status"] == "succeeded" and run["digest"] == _digest(run["files"]),
        "unsuccessful_run",
    )
    source = GitSource.model_validate(initial["git_source"])
    source.check(initial["files"])
    root = Path(repository).absolute()
    _check(os.pathsep not in str(root), "invalid_checkout")
    original = json.loads(prepare(root, source.commit, list(source.blobs), 0))
    _check(
        original["git_source"] == source.model_dump() and original["files"] == initial["files"],
        "source_mismatch",
    )
    _clean(root)
    _check(_one(root, "rev-parse", "HEAD") == source.commit, "base_moved")
    branch = _one(root, "symbolic-ref", "HEAD")
    origins = _lineage(initial["files"], run["edits"], run["files"])
    changes = _changes(root, source, initial["files"], run["files"], origins)
    with tempfile.TemporaryDirectory() as tmp:
        objects = Path(tmp) / "objects"
        objects.mkdir()
        tree = _materialize(
            root,
            source.commit,
            changes,
            {
                "GIT_INDEX_FILE": tmp + "/index",
                "GIT_OBJECT_DIRECTORY": str(objects),
                "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(root / ".git/objects"),
            },
        )
    suffix = "polyagent-" + run["run_id"]
    review = {
        "operation": "local_commit",
        "root": str(root),
        "base_ref": branch,
        "base": source.commit,
        "session": run["session_id"],
        "run": run["run_id"],
        "input_version": initial["version"],
        "input_digest": _digest(initial["files"]),
        "version": run["version"],
        "workspace_digest": run["digest"],
        "branch": suffix,
        "destination": str(root.parent / suffix),
        "tree": tree,
        "changes": changes,
        "full_tree_tested": False,
    }
    return {"review": review, "digest": _digest(review)}


def _base(root, review):
    _clean(root)
    _check(
        _one(root, "rev-parse", "HEAD") == review["base"]
        and _one(root, "symbolic-ref", "HEAD") == review["base_ref"],
        "base_moved",
    )


def _destination(target, root, review):
    _check(
        target.is_dir()
        and target.resolve() == target
        and (target / ".git").is_file()
        and not (target / ".git").is_symlink(),
        "destination_occupied",
    )
    _check(
        _one(target, "rev-parse", "--path-format=absolute", "--git-common-dir")
        == str(root / ".git")
        and _one(target, "symbolic-ref", "HEAD") == "refs/heads/" + review["branch"],
        "destination_occupied",
    )


def _confirm(root, review, message):
    target = Path(review["destination"])
    _destination(target, root, review)
    _clean(target)
    commit = _one(target, "rev-parse", "HEAD")
    _check(
        _one(target, "show", "--no-patch", "--format=%P%n%T%n%B", commit)
        == "\n".join([review["base"], review["tree"], message]),
        "unexpected_commit",
    )
    _check(_one(root, "rev-parse", "refs/heads/" + review["branch"]) == commit, "ref_moved")
    return commit


def _message(review, approval):
    return "Apply reviewed runtime changes for " + review["run"] + "\n\nApproval: " + approval


def _apply(proposal, approval):
    review = proposal["review"]
    _check(_digest(review) == approval == proposal["digest"], "approval_mismatch")
    root = Path(review["root"])
    target = Path(review["destination"])
    message = _message(review, approval)
    _base(root, review)
    present = os.path.lexists(target)
    if not present:
        _git(
            root,
            "worktree",
            "add",
            "--no-checkout",
            "-b",
            review["branch"],
            str(target),
            review["base"],
        )
        _destination(target, root, review)
        _check(
            _materialize(target, review["base"], review["changes"], {}) == review["tree"],
            "index_mismatch",
        )
        _git(target, "checkout-index", "--all")
        for name, entry in review["changes"].items():
            file = target / name
            if entry["after"] is None:
                _check(not os.path.lexists(file), "deleted_path_present")
            else:
                _check(
                    file.resolve() == file
                    and file.is_file()
                    and file.read_bytes() == entry["after"].encode(),
                    "checkout_conversion",
                )
        _base(root, review)
        _destination(target, root, review)
        _check(
            _one(target, "rev-parse", "HEAD") == review["base"]
            and _one(target, "write-tree") == review["tree"],
            "index_mismatch",
        )
        _git(target, "commit", "-m", message)
    commit = _confirm(root, review, message)
    _base(root, review)
    return {**proposal, "commit": commit, "reconciled": present}


def read_handoff(args, token):
    response = httpx.get(
        f"http://127.0.0.1:{args.port}/runs/{UUID(args.run_id)}/git-handoff",
        headers={"Authorization": "Bearer " + token},
        trust_env=False,
        follow_redirects=False,
        timeout=10,
    )
    if response.status_code == 422 and response.json().get("detail") == "workspace_advanced":
        raise SnapshotError("workspace_advanced")
    run = response.raise_for_status().json()
    _check(run["run_id"] == args.run_id, "wrong_run")
    return run


def resolve(args, token):
    run = read_handoff(args, token)
    return plan(args.repository, run, run["initial"])


def handoff(args, token):
    proposal = resolve(args, token)
    if args.approve is not None:
        return _apply(proposal, args.approve)
    return proposal
