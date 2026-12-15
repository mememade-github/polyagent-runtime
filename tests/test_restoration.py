"""The owner's working files and the already published branch are distinct."""

import os

import pytest
from test_publication import git, site

from polyagent_runtime import publication as pub
from polyagent_runtime import restoration as work
from polyagent_runtime.git_snapshot import SnapshotError


@pytest.mark.parametrize("fmt", ["sha1", "sha256"])
def test_restore_with_lost_reply(tmp_path, monkeypatch, fmt):
    root, receiver, local, commit = site(tmp_path, fmt)
    item = local["review"]
    target = tmp_path / item["branch"]
    run = item["run"]
    key = pub.delivery(local)["digest"]
    published = pub.publish(local, key)
    plan = work.restore(root, run, None)
    approval = plan["digest"]
    assert "second" in plan["review"]["reverse_diff"]
    with pytest.raises(SnapshotError, match="approval_mismatch"):
        work.restore(root, run, key)
    assert git(target, "rev-parse", "HEAD") == commit
    seen = []
    command = work._git

    def lost(repo, *args, **kwargs):
        result = command(repo, *args, **kwargs)
        if args[0] == "switch":
            seen.append(args)
            raise TimeoutError
        return result

    monkeypatch.setattr(work, "_git", lost)
    with pytest.raises(TimeoutError):
        work.restore(root, run, approval)
    state = work.restore(root, run, approval)
    assert state["state"] == "restored" and len(seen) == 1
    assert state["current"] == item["base"] == git(root, "rev-parse", "HEAD")
    assert git(target, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert git(root, "rev-parse", item["branch"]) == state["preserved"] == commit
    assert git(receiver, "rev-parse", published["ref"]) == commit
    assert pub.status(root, key) == published
    assert not (target / "lib/result.txt").exists()
    assert (target / "old").read_text() == "original\n" and (
        target / "script"
    ).read_text() == "first\n"
    git(target, "switch", item["branch"])
    assert (target / "script").read_text() == "second\n"
    assert work.restore(root, run, approval)["state"] == "unknown"
    assert len(seen) == 1 and git(target, "rev-parse", "HEAD") == commit


@pytest.mark.parametrize("kind", ["ignored", "private", "tracked", "mode", "primary"])
def test_preserve_local_changes(tmp_path, kind):
    root, _receiver, local, commit = site(tmp_path)
    run = local["review"]["run"]
    target = tmp_path / local["review"]["branch"]
    key = work.restore(root, run, None)["digest"]
    if kind == "ignored":
        (root / ".git/info/exclude").write_text("old\n")
        (target / "old").write_text("private\n")
    elif kind == "private":
        (target / "secret").write_text("personal")
    elif kind == "tracked":
        (target / "script").write_text("later")
    elif kind == "mode":
        git(root, "config", "core.filemode", "false")
        (target / "script").chmod(0o644)
    else:
        (root / "old").write_text("private")
    files = [p for directory in (root, target) for p in directory.iterdir() if p.is_file()]
    before = [(p.read_bytes(), p.stat().st_mode) for p in files]
    with pytest.raises(SnapshotError, match="dirty_checkout|private_changes"):
        work.restore(root, run, key)
    assert git(target, "rev-parse", "HEAD") == commit
    assert before == [(p.read_bytes(), p.stat().st_mode) for p in files]
    assert not pub._ref(root, work._intent(key))


def test_same_stat_different_bytes(tmp_path):
    root, _receiver, local, commit = site(tmp_path)
    item = local["review"]
    path = tmp_path / item["branch"]
    git(root, "config", "core.trustctime", "false")
    git(root, "config", "core.checkStat", "minimal")
    source = path / "script"
    previous = source.stat().st_mtime - 150
    os.utime(source, (previous, previous))
    git(path, "update-index", "--refresh")
    t = source.stat()
    key = work.restore(root, item["run"], None)["digest"]
    source.write_bytes(b"secret\n")
    os.utime(source, ns=(t.st_atime_ns, t.st_mtime_ns))
    with pytest.raises(SnapshotError, match="dirty_checkout|private_changes"):
        work.restore(root, item["run"], key)
    assert source.read_bytes() == b"secret\n"
    assert git(path, "rev-parse", "HEAD") == commit


def test_ignored_newline_change(tmp_path):
    root, _receiver, local, commit = site(tmp_path)
    item = local["review"]
    target = tmp_path / item["branch"]
    key = work.restore(root, item["run"], None)["digest"]
    (root / ".git/info/attributes").write_text("script text\n")
    (target / "script").write_bytes(b"second\r\n")
    with pytest.raises(SnapshotError, match="dirty_checkout|private_changes"):
        work.restore(root, item["run"], key)
    assert (target / "script").read_bytes() == b"second\r\n" and git(
        target, "rev-parse", "HEAD"
    ) == commit
