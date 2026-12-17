"""Exercise owner-side selection using disposable, local-only Git fixtures."""

import json
import subprocess
from hashlib import sha256

import pytest

from polyagent_runtime.git_snapshot import SnapshotError, prepare
from polyagent_runtime.workspace import WorkspaceError, observe


@pytest.mark.parametrize("fmt", ["sha1", "sha256"])
def test_git_selection_rejects_links_secrets_and_external_object_stores(tmp_path, fmt):
    repo = tmp_path / "trusted"
    repo.mkdir()

    def git(*args):
        return (
            subprocess.check_output(
                [
                    "git",
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    *args,
                ],
                cwd=repo,
                env={"PATH": "/usr/local/bin:/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null"},
            )
            .decode()
            .strip()
        )

    git("init", "-q", "--object-format=" + fmt)
    (repo / "ok").write_text("yes")
    (repo / "private").write_text("secret")
    (repo / "test.txt").write_text("password=test")
    (repo / "credentials.json").write_text("{}")
    (repo / "large").write_bytes(b"y" * 100_001)
    (repo / "link").symlink_to("../other")
    git("add", ".")
    git("commit", "-qm", "first")
    commit = git("rev-parse", "HEAD")
    assert json.loads(prepare(repo, commit, ["ok"], 0))["files"] == {"ok": "yes"}
    for path in [
        "link",
        "../other",
        "credentials.json",
        ".git/HEAD",
        "bad.key",
        "large",
        "missing",
    ]:
        with pytest.raises(SnapshotError):
            prepare(repo, commit, ["ok", path], 0)
    with pytest.raises(WorkspaceError, match="sensitive_content"):
        prepare(repo, commit, ["test.txt"], 0)
    for rev in ["HEAD", commit[:12], git("rev-parse", "HEAD:ok")]:
        with pytest.raises(SnapshotError):
            prepare(repo, rev, ["ok"], 0)
    linked = tmp_path / "alias"
    linked.symlink_to(repo)
    with pytest.raises(SnapshotError):
        prepare(linked, commit, ["ok"], 0)
    git("update-index", "--add", "--cacheinfo", f"160000,{commit},sub")
    git("commit", "-qm", "add gitlink")
    with pytest.raises(SnapshotError, match="regular_files_only"):
        prepare(repo, git("rev-parse", "HEAD"), ["sub"], 0)
    (repo / "pkg" / "nested").mkdir(parents=True)
    (repo / "pkg" / "main.py").write_text("print(42)")
    (repo / "pkg" / "nested" / "view.py").write_bytes(b"print(7)\r\n")
    (repo / "pkg2").mkdir()
    (repo / "pkg2" / "other").write_text("unselected")
    git("add", ".")
    git("commit", "-qm", "nested sources")
    pinned = git("rev-parse", "HEAD")
    (repo / "pkg" / "main.py").write_text("not committed")
    files = ["ok", "pkg/main.py", "pkg/nested/view.py"]
    assert prepare(repo, pinned, ["ok"], 1, trees=["pkg"]) == prepare(repo, pinned, files, 1)
    for paths, trees in [
        ([], []),
        (["pkg"], []),
        ([], ["ok"]),
        ([], ["missing"]),
        (["pkg/main.py"], ["pkg"]),
        ([], ["pkg", "pkg/nested"]),
    ]:
        with pytest.raises(SnapshotError):
            prepare(repo, pinned, paths, 0, trees=trees)

    (repo / "pkg" / "nested" / "link").symlink_to("../../private")
    git("add", ".")
    git("commit", "-qm", "link inside the selection")
    with pytest.raises(SnapshotError, match="regular_files_only"):
        prepare(repo, git("rev-parse", "HEAD"), [], 0, trees=["pkg"])
    assert prepare(repo, pinned, ["ok"], 1, trees=["pkg"]) == prepare(repo, pinned, files, 1)
    git("worktree", "add", "--detach", str(tmp_path / "other"), commit)
    with pytest.raises(SnapshotError, match="requires_standalone_checkout"):
        prepare(tmp_path / "other", commit, ["ok"], 0)
    (repo / ".git/objects/info/alternates").write_text("/nonexistent\n")
    with pytest.raises(SnapshotError, match="requires_standalone_checkout"):
        prepare(repo, commit, ["ok"], 0)


def test_symbol_pages_and_incomplete_source():
    text = '"""class NotReal:\n"""\n' + "".join(f"def f{n}(): pass\n" for n in range(7))
    tree = {"a.py": text}
    first = observe(tree, "workspace_symbols", {"path": "a.py", "offset": 0})
    second = observe(tree, "workspace_symbols", {"path": "a.py", "offset": first["next"]})
    assert first["next"] == 5 and second["next"] is None
    assert [hit["name"] for hit in first["symbols"] + second["symbols"]] == [
        f"f{n}" for n in range(7)
    ]
    search = observe(tree, "workspace_list", {"query": "def f", "offset": 5})
    assert search["matches"][0]["line_sha256"] == second["symbols"][0]["line_sha256"]
    assert search["matches"][0]["line_sha256"] == sha256(b"def f5(): pass").hexdigest()
    with pytest.raises(WorkspaceError, match="invalid_python_tokens"):
        observe({"a.py": "class A("}, "workspace_symbols", {"path": "a.py", "offset": 0})
