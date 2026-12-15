"""Publish an approved Git delta to a mutually registered, local bare receiver."""

import json
import re
from pathlib import Path

from .handoff import _base, _check, _confirm, _git, _message, _one, resolve
from .storage import _digest


def _route(root):
    configured = _one(root, "config", "--local", "--get-all", "polyagent.receiver")
    receiver = Path(configured)
    _check(
        receiver.is_absolute()
        and receiver.resolve(strict=True) == receiver
        and receiver != root
        and not receiver.is_relative_to(root)
        and not root.is_relative_to(receiver)
        and _one(receiver, "rev-parse", "--is-bare-repository") == "true"
        and _one(receiver, "rev-parse", "--absolute-git-dir") == configured
        and _one(receiver, "config", "--local", "--get-all", "polyagent.acceptFrom") == str(root),
        "unregistered_receiver",
    )
    stat = receiver.stat()
    return {"path": configured, "device": stat.st_dev, "inode": stat.st_ino}


def _ref(repo, name):
    # Read direct references only. A symbolic target must not redirect a write.
    entries = _git(repo, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)", name)
    if not entries:
        return None
    ref, oid, symbolic = entries.decode().rstrip("\n").split("\0")
    _check(ref == name and not symbolic, "unexpected_ref")
    return oid


def _create(repo, checks, refs, updates=None):
    transaction = [
        "start",
        *(f"verify {name} {oid}" for name, oid in checks.items()),
        *(f"create {name} {oid}" for name, oid in refs.items()),
        *(f"update {name} {new} {old}" for name, (new, old) in (updates or {}).items()),
        "prepare",
        "commit",
    ]
    _git(repo, "update-ref", "--no-deref", "--stdin", data=("\n".join(transaction) + "\n").encode())


def _outbox(key):
    _check(re.fullmatch("[a-f0-9]{64}", key), "invalid_operation")
    return "refs/polyagent/outbox/" + key


def _receipt(key):
    return "refs/polyagent/published/" + key


def status(root, key):
    oid = _ref(root, _outbox(key))
    _check(oid, "not_sent")
    review = json.loads(_git(root, "cat-file", "blob", oid))
    _check(_digest(review) == key and review["root"] == str(root), "invalid_intent")
    _check(_route(root) == review["receiver"], "receiver_changed")
    receiver = Path(review["receiver"]["path"])
    recorded = _ref(receiver, _receipt(key))
    current = _ref(receiver, review["ref"])
    _check(recorded in (None, review["commit"]), "receipt_mismatch")
    state = "unknown"
    if recorded:
        state = "published" if current == recorded else "moved"
    return {
        "operation": key,
        "state": state,
        "recorded": recorded,
        "current": current,
        "ref": review["ref"],
        "receiver": str(receiver),
    }


def delivery(local):
    item = local["review"]
    _check(local["digest"] == _digest(item), "approval_mismatch")
    root = Path(item["root"])
    _base(root, item)
    commit = _confirm(root, item, _message(item, local["digest"]))
    route = _route(root)
    receiver = Path(route["path"])
    ref = "refs/heads/" + item["branch"]
    _check(_ref(receiver, item["base_ref"]) == item["base"], "receiver_base_moved")
    _check(not _ref(receiver, ref), "receiver_ref_exists")
    review = {
        "operation": "publish_git",
        "root": str(root),
        "receiver": route,
        "ref": ref,
        "commit": commit,
        "base_ref": item["base_ref"],
        "base": item["base"],
        "tree": item["tree"],
        "commit_record": _git(root, "cat-file", "commit", commit).decode(),
        "local_decision": local["digest"],
        "run": item["run"],
        "workspace_digest": item["workspace_digest"],
    }
    return {"review": review, "digest": _digest(review)}


def _transfer(receiver, review, key, pack):
    """The private receiver imports objects first. Only the transaction makes a branch visible."""
    _check(
        _ref(receiver, review["base_ref"]) == review["base"] and not _ref(receiver, review["ref"]),
        "receiver_changed",
    )
    _git(receiver, "index-pack", "--strict", "--stdin", data=pack)
    _check(
        _one(receiver, "show", "--no-patch", "--format=%P%n%T", review["commit"])
        == review["base"] + "\n" + review["tree"],
        "receiver_object_mismatch",
    )
    _create(
        receiver,
        {review["base_ref"]: review["base"]},
        {review["ref"]: review["commit"], _receipt(key): review["commit"]},
    )


def publish(local, approval):
    root = Path(local["review"]["root"])
    if approval and _ref(root, _outbox(approval)):
        previous = status(root, approval)
        _check(previous["ref"] == "refs/heads/" + local["review"]["branch"], "wrong_run")
        return previous
    plan = delivery(local)
    if approval is None:
        return plan
    _check(plan["digest"] == approval, "approval_mismatch")
    review = plan["review"]
    commit, base = review["commit"], review["base"]
    pack = _git(root, "pack-objects", "--stdout", "--revs", data=f"{commit}\n^{base}\n".encode())
    manifest = (
        _git(root, "hash-object", "-w", "--stdin", "--no-filters", data=json.dumps(review).encode())
        .decode()
        .strip()
    )
    _check(delivery(local) == plan, "publication_changed")
    _create(root, {review["base_ref"]: base, review["ref"]: commit}, {_outbox(approval): manifest})
    _check(_route(root) == review["receiver"], "receiver_changed")
    _transfer(Path(review["receiver"]["path"]), review, approval, pack)
    return status(root, approval)


def publish_git(args, token):
    return publish(resolve(args, token), args.approve)
