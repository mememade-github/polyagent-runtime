"""Real Git object transport, ref transactions and restart after a lost response."""

import subprocess

import pytest
from test_handoff import git, setup

from polyagent_runtime import publication as pub
from polyagent_runtime.git_snapshot import SnapshotError
from polyagent_runtime.handoff import _apply, plan


def site(tmp_path, fmt="sha1"):
    root, _base, initial, run = setup(tmp_path, fmt)
    receiver = tmp_path / "receiver.git"
    git(root, "clone", "--bare", "--no-local", str(root), str(receiver))
    git(root, "config", "--local", "polyagent.receiver", str(receiver))
    git(receiver, "config", "--local", "polyagent.acceptFrom", str(root))
    local = plan(root, run, initial)
    applied = _apply(local, local["digest"])
    return root, receiver, local, applied["commit"]


@pytest.mark.parametrize("fmt", ["sha1", "sha256"])
def test_transfer_and_reconcile(tmp_path, fmt, monkeypatch):
    root, receiver, local, commit = site(tmp_path, fmt)
    plan = pub.publish(local, None)
    key = plan["digest"]
    ref = plan["review"]["ref"]
    assert key != local["digest"] and pub._ref(receiver, ref) is None
    with pytest.raises(SnapshotError, match="approval_mismatch"):
        pub.publish(local, local["digest"])
    deliver = pub._transfer
    attempts = []

    def lost(*args):
        assert pub.status(root, key)["state"] == "unknown"
        attempts.append(key)
        deliver(*args)
        raise ConnectionError

    monkeypatch.setattr(pub, "_transfer", lost)
    with pytest.raises(ConnectionError):
        pub.publish(local, key)
    recovered = pub.publish(local, key)
    assert recovered["state"] == "published"
    assert recovered["current"] == recovered["recorded"] == commit
    assert git(receiver, "show", ref + ":lib/result.txt") == "hello"
    assert git(receiver, "rev-parse", ref + "^{tree}") == local["review"]["tree"]
    assert git(receiver, "rev-parse", "HEAD") == local["review"]["base"]
    git(receiver, "update-ref", ref, local["review"]["base"], commit)
    assert pub.publish(local, key)["state"] == "moved"
    assert attempts == [key] and git(receiver, "rev-parse", ref) == local["review"]["base"]


@pytest.mark.parametrize("when", ["before", "after_pack"])
def test_receiving_ref_race(tmp_path, monkeypatch, when):
    _root, receiver, local, _commit = site(tmp_path)
    plan = pub.delivery(local)
    ref = plan["review"]["ref"]
    key = plan["digest"]
    other = local["review"]["base"]
    if when == "before":
        git(receiver, "update-ref", ref, other)
        with pytest.raises(SnapshotError, match="receiver_ref_exists"):
            pub.publish(local, key)
    else:
        original = pub._create

        def race(repo, checks, refs):
            if repo == receiver:
                git(receiver, "update-ref", ref, other)
            original(repo, checks, refs)

        monkeypatch.setattr(pub, "_create", race)
        with pytest.raises(subprocess.CalledProcessError):
            pub.publish(local, key)
        assert pub.publish(local, key)["state"] == "unknown"
    assert git(receiver, "rev-parse", ref) == other and not pub._ref(receiver, pub._receipt(key))


def test_registration_and_baseline(tmp_path):
    root, receiver, local, _commit = site(tmp_path)
    plan = pub.delivery(local)
    key = plan["digest"]
    git(receiver, "config", "--local", "polyagent.acceptFrom", str(tmp_path))
    with pytest.raises(SnapshotError, match="unregistered_receiver"):
        pub.publish(local, key)
    git(receiver, "config", "--local", "polyagent.acceptFrom", str(root))
    head = git(receiver, "rev-parse", "HEAD")
    tree = git(receiver, "rev-parse", "HEAD^{tree}")
    new = git(
        receiver,
        "-c",
        "user.name=Operator",
        "-c",
        "user.email=op@example.invalid",
        "commit-tree",
        tree,
        "-p",
        head,
        "-m",
        "separate",
    )
    git(receiver, "update-ref", local["review"]["base_ref"], new, head)
    with pytest.raises(SnapshotError, match="receiver_base_moved"):
        pub.publish(local, key)
    assert git(receiver, "rev-parse", "HEAD") == new and not pub._ref(
        receiver, plan["review"]["ref"]
    )


def test_no_second_transfer_after_owner_failure(tmp_path, monkeypatch):
    root, receiver, local, _commit = site(tmp_path)
    op = pub.delivery(local)["digest"]
    attempts = []

    def before_transfer(*args):
        attempts.append(op)
        raise TimeoutError

    monkeypatch.setattr(pub, "_transfer", before_transfer)
    with pytest.raises(TimeoutError):
        pub.publish(local, op)
    assert pub.publish(local, op)["state"] == "unknown"
    assert attempts == [op] and not pub._ref(receiver, pub._receipt(op))
    git(receiver, "config", "--local", "polyagent.acceptFrom", str(tmp_path))
    with pytest.raises(SnapshotError, match="unregistered_receiver"):
        pub.status(root, op)


def test_racing_publishers_create_a_single_outbox_entry(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    root, receiver, local, commit = site(tmp_path)
    op = pub.delivery(local)["digest"]
    reserve = pub._create
    rendezvous = Barrier(2)

    def together(repo, checks, refs):
        if repo == root:
            rendezvous.wait(10)
        reserve(repo, checks, refs)

    monkeypatch.setattr(pub, "_create", together)

    def sender():
        try:
            return pub.publish(local, op)["state"]
        except subprocess.CalledProcessError:
            return "stopped"

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = [workers.submit(sender) for _ in range(2)]
        assert sorted(f.result() for f in outcomes) == ["published", "stopped"]
    assert pub.status(root, op)["recorded"] == commit
    assert pub._ref(receiver, pub._receipt(op)) == commit
