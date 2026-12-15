"""Inverse commits must preserve later work and never roll back a different target."""

import os
import subprocess

import pytest
from test_publication import git, site

from polyagent_runtime import publication as pub
from polyagent_runtime import reversal as undo
from polyagent_runtime.git_snapshot import SnapshotError
from polyagent_runtime.restoration import restore


@pytest.mark.parametrize("fmt", ["sha1", "sha256"])
def test_separate_approvals(tmp_path, fmt, monkeypatch):
    root, receiver, local, commit = site(tmp_path, fmt)
    item = local["review"]
    run = item["run"]
    key = pub.delivery(local)["digest"]
    sent = pub.publish(local, key)
    ref = sent["ref"]
    # A local restoration does not change the remote or make its inverse impossible.
    restore(root, run, restore(root, run, None)["digest"])
    proposal = undo.reverse(root, key, None)
    digest = proposal["digest"]
    assert git(receiver, "rev-parse", ref) == commit
    assert not pub._ref(root, "refs/polyagent/reversal/" + key)
    with pytest.raises(SnapshotError, match="approval_mismatch"):
        undo.reverse(root, key, key)
    with pytest.raises(SnapshotError, match="approval_mismatch"):
        undo.reverse(root, key, digest[:11] + "0" * 64)
    attempts = []
    original = undo._deliver

    def cut(*args):
        attempts.append(key)
        original(*args)
        raise TimeoutError

    monkeypatch.setattr(undo, "_deliver", cut)
    with pytest.raises(TimeoutError):
        undo.reverse(root, key, digest)
    result = undo.reverse(root, key, digest)
    assert result["state"] == "reversed" and attempts == [key]
    assert result == undo.reverse(root, key, None)
    current = git(receiver, "rev-parse", ref)
    assert current == result["recorded"] == proposal["review"]["inverse"]
    assert git(receiver, "rev-parse", ref + "^") == commit
    assert git(receiver, "rev-parse", ref + "^{tree}") == git(receiver, "rev-parse", "HEAD^{tree}")
    assert git(receiver, "show", ref + ":old") == "original"
    assert git(root, "rev-parse", ref) == commit
    assert pub.status(root, key)["state"] == "moved"


def test_raced_receiver(tmp_path, monkeypatch):
    root, receiver, local, commit = site(tmp_path)
    key = pub.delivery(local)["digest"]
    ref = pub.publish(local, key)["ref"]
    approval = undo.reverse(root, key, None)["digest"]
    other = git(
        receiver,
        "-c",
        "user.name=Operator",
        "-c",
        "user.email=test@example.invalid",
        "commit-tree",
        commit + "^{tree}",
        "-p",
        commit,
        "-m",
        "other",
    )
    original = pub._create

    def race(repo, *args):
        if repo == receiver:
            git(receiver, "update-ref", ref, other, commit)
        original(repo, *args)

    monkeypatch.setattr(pub, "_create", race)
    with pytest.raises(subprocess.CalledProcessError):
        undo.reverse(root, key, approval)
    assert undo.reverse(root, key, approval)["state"] == "moved"
    assert (
        git(receiver, "rev-parse", ref) == other and pub._ref(receiver, undo._receipt(key)) is None
    )


@pytest.mark.skipif(not os.getenv("RUNTIME_TEST_GITEA"), reason="Needs a Gitea executable")
def test_gitea_inverse(tmp_path, monkeypatch):
    from test_forge import provision

    root, _receiver, local, commit = site(tmp_path)
    base = local["review"]["base"]
    with provision(tmp_path / "service", root, base, git(root, "branch", "--show-current")) as (
        sender,
        audit,
    ):
        push = sender.execute(local, None)
        key = push["digest"]
        sender.execute(local, key)
        review = sender.execute(local, None, key)
        assert sender.execute(local, review["digest"], key)["state"] == "review_open"
        with pytest.raises(SnapshotError):
            undo.reverse(root, review["digest"], None, sender)
        decision = undo.reverse(root, key, None, sender)
        called = []
        send = sender.send

        def cut(*args, **kwargs):
            called.append("sent")
            send(*args, **kwargs)
            raise TimeoutError

        monkeypatch.setattr(sender, "send", cut)
        with pytest.raises(TimeoutError):
            undo.reverse(root, key, decision["digest"], sender)
        observed = undo.reverse(root, key, decision["digest"], sender)
        assert observed["state"] == "reversed" and called == ["sent"]
        assert sender.receipt(root, key)["state"] == "moved"
        assert sender.receipt(root, review["digest"])["state"] == "moved"
        assert sender.refs(root, push["review"]) == (base, observed["inverse"])
        proof = (
            audit.get(sender.path + "/git/commits/" + observed["inverse"]).raise_for_status().json()
        )
        assert [c["sha"] for c in proof["parents"]] == [commit]
        import base64

        from polyagent_runtime.handoff import _git

        trial = tmp_path / "observer"
        trial.mkdir()
        git(trial, "init", "--bare", "-q")
        value = "auditor:" + audit.headers["Authorization"].split()[-1]
        env = {
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": "Authorization: Basic "
            + base64.b64encode(value.encode()).decode(),
        }
        _git(
            trial,
            "-c",
            "protocol.http.allow=always",
            "fetch",
            "--no-tags",
            sender.repository + ".git",
            observed["ref"],
            env=env,
        )
        print(
            "API tree field",
            proof["commit"]["tree"]["sha"],
            "actual inverse",
            observed["inverse"],
            "tree",
            git(trial, "rev-parse", "FETCH_HEAD^{tree}"),
        )
        assert git(trial, "rev-parse", "FETCH_HEAD") == observed["inverse"]
        assert git(trial, "rev-parse", "FETCH_HEAD^") == commit
        assert git(trial, "rev-parse", "FETCH_HEAD^{tree}") == git(root, "rev-parse", "HEAD^{tree}")
        assert git(trial, "show", "FETCH_HEAD:old") == "original"
        assert git(trial, "ls-tree", "-r", "FETCH_HEAD") == git(root, "ls-tree", "-r", "HEAD")
        assert git(root, "rev-parse", observed["ref"]) == commit
        print(
            "auditor read parent",
            commit,
            "baseline tree",
            git(trial, "rev-parse", "FETCH_HEAD^{tree}"),
            "inverse",
            observed["inverse"],
        )
