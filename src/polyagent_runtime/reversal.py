"""Advance an unchanged published branch to a reviewed inverse commit."""

import json
import re
import tempfile
import time
from pathlib import Path

from . import publication as pub
from .forge import _load
from .handoff import _check, _git, _one
from .storage import _digest


def _publication(root, key, forge):
    if forge:
        item = _load(root, key)
        _check(
            item["operation"] == "gitea_push" and item["forge"] == forge.identity(), "forge_changed"
        )
    else:
        oid = pub._ref(root, pub._outbox(key))
        _check(oid, "not_sent")
        item = json.loads(_git(root, "cat-file", "blob", oid))
        _check(
            item["operation"] == "publish_git"
            and _digest(item) == key
            and item["root"] == str(root)
            and pub._route(root) == item["receiver"],
            "receiver_changed",
        )
        receiver = Path(item["receiver"]["path"])
        _check(pub._ref(receiver, pub._receipt(key)) == item["commit"], "missing_publication")
    return item


def _refs(root, item, forge):
    if forge:
        return forge.refs(root, item)
    receiver = Path(item["receiver"]["path"])
    return pub._ref(receiver, item["base_ref"]), pub._ref(receiver, item["ref"])


def _proposal(root, key, source, issued, forge):
    base, commit = source["base"], source["commit"]
    _check(_refs(root, source, forge) == (base, commit), "publication_changed")
    _check(_one(root, "show", "--no-patch", "--format=%P", commit) == base, "unexpected_parent")
    tree = _one(root, "rev-parse", base + "^{tree}")
    message = f"Restore the tree before {commit}\n\nPublication: {key}"
    stamp = f"@{issued} +0000"
    with tempfile.TemporaryDirectory() as tmp:
        env = {
            "GIT_OBJECT_DIRECTORY": tmp,
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(root / ".git/objects"),
            "GIT_AUTHOR_DATE": stamp,
            "GIT_COMMITTER_DATE": stamp,
        }
        revision = (
            _git(root, "commit-tree", tree, "-p", commit, "-m", message, env=env).decode().strip()
        )
        record = _git(root, "cat-file", "commit", revision, env=env).decode()
    review = {
        "operation": "reverse_publication",
        "publication": key,
        "source": source,
        "tree": tree,
        "inverse": revision,
        "record": record,
        "issued": issued,
        "diff": _git(
            root,
            "diff",
            "--no-color",
            "--no-textconv",
            "--no-ext-diff",
            "--binary",
            "--full-index",
            commit,
            base,
            "--",
        ).decode(),
    }
    return review


def _receipt(key):
    return "refs/polyagent/reversed/" + key


def _status(root, source, review, forge):
    base, current = _refs(root, source, forge)
    recorded = None
    if not forge:
        recorded = pub._ref(Path(source["receiver"]["path"]), _receipt(review["publication"]))
    state = "unknown"
    if base != source["base"] or current not in (source["commit"], review["inverse"]):
        state = "moved"
    elif current == review["inverse"] and (forge or recorded == current):
        state = "reversed"
    return {
        "state": state,
        "publication": review["publication"],
        "current": current,
        "base": base,
        "inverse": review["inverse"],
        "previous": source["commit"],
        "ref": source["ref"],
        "tree": review["tree"],
        "recorded": recorded,
    }


def _deliver(root, source, review, forge):
    previous, revision = source["commit"], review["inverse"]
    _check(
        _one(root, "show", "--no-patch", "--format=%P%n%T", revision)
        == previous + "\n" + review["tree"],
        "wrong_inverse",
    )
    if forge:
        forge.send(root, {**source, "commit": revision}, expected=previous)
        return
    receiver = Path(source["receiver"]["path"])
    pack = _git(
        root, "pack-objects", "--stdout", "--revs", data=f"{revision}\n^{previous}\n".encode()
    )
    _git(receiver, "index-pack", "--strict", "--stdin", data=pack)
    pub._create(
        receiver,
        {source["base_ref"]: source["base"], pub._receipt(review["publication"]): previous},
        {_receipt(review["publication"]): revision},
        {source["ref"]: (revision, previous)},
    )


def reverse(root, key, approval, forge=None):
    source = _publication(root, key, forge)
    reservation = "refs/polyagent/reversal/" + key
    oid = pub._ref(root, reservation)
    if oid:
        review = json.loads(_git(root, "cat-file", "blob", oid))
        _check(review["publication"] == key and review["source"] == source, "invalid_intent")
        _check(
            approval is None or approval == f"{review['issued']}-{_digest(review)}",
            "approval_mismatch",
        )
        return _status(root, source, review, forge)
    if approval is not None:
        _check(re.fullmatch("[0-9]{10}-[a-f0-9]{64}", approval), "approval_mismatch")
    issued = int(approval[:10]) if approval else int(time.time())
    review = _proposal(root, key, source, issued, forge)
    decision = f"{issued}-{_digest(review)}"
    if approval is None:
        return {"review": review, "digest": decision}
    _check(approval == decision, "approval_mismatch")
    revision = (
        _git(root, "hash-object", "-t", "commit", "-w", "--stdin", data=review["record"].encode())
        .decode()
        .strip()
    )
    _check(revision == review["inverse"], "wrong_inverse")
    oid = (
        _git(root, "hash-object", "-w", "--stdin", "--no-filters", data=json.dumps(review).encode())
        .decode()
        .strip()
    )
    pub._create(root, {}, {reservation: oid, "refs/polyagent/inverse/" + key: revision})
    _check(
        _publication(root, key, forge) == source
        and _refs(root, source, forge) == (source["base"], source["commit"]),
        "publication_changed",
    )
    _deliver(root, source, review, forge)
    return _status(root, source, review, forge)
