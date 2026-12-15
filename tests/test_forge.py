"""Optional real Git HTTP and review API checks against a temporary loopback Gitea."""

import getpass
import os
import secrets
import socket
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from test_handoff import git, setup

from polyagent_runtime.forge import Gitea
from polyagent_runtime.git_snapshot import SnapshotError
from polyagent_runtime.handoff import _apply, plan


@contextmanager
def server(directory):
    import pgserver

    binary = Path(os.environ["RUNTIME_TEST_GITEA"]).absolute()
    directory.mkdir(mode=0o700)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    pgpath = directory / "pg"
    config = directory / "app.ini"
    config.write_text(f"""APP_NAME = Private runtime trial
RUN_MODE = prod
[security]
INSTALL_LOCK = true
SECRET_KEY = {secrets.token_hex(32)}
INTERNAL_TOKEN = {secrets.token_hex(64)}
[server]
ROOT_URL = {origin}/
HTTP_ADDR = 127.0.0.1
HTTP_PORT = {port}
DISABLE_SSH = true
OFFLINE_MODE = true
[database]
DB_TYPE = postgres
HOST = {pgpath}
NAME = postgres
USER = postgres
SSL_MODE = disable
[service]
DISABLE_REGISTRATION = true
[repository]
DEFAULT_BRANCH = main
[actions]
ENABLED = false
[log]
MODE = console
LEVEL = Warn
""")
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": str(directory),
        "USER": getpass.getuser(),
    }
    command = [str(binary), "-w", str(directory), "-c", str(config)]
    with pgserver.get_server(pgpath), (directory / "output").open("wb") as log:

        def admin(*args):
            return subprocess.check_output(
                [*command, *args], cwd=directory, env=env, stderr=log, timeout=60
            )

        admin("migrate")
        users = {}
        for login in ("sender", "auditor"):
            admin(
                "admin",
                "user",
                "create",
                "--username",
                login,
                "--email",
                login + "@example.invalid",
                "--random-password",
                "--must-change-password=false",
            )
            token = (
                admin(
                    "admin",
                    "user",
                    "generate-access-token",
                    "--username",
                    login,
                    "--scopes",
                    "write:repository,read:user,write:issue",
                    "--raw",
                )
                .decode()
                .strip()
                .splitlines()[-1]
            )
            users[login] = token
        users["setup"] = (
            admin(
                "admin",
                "user",
                "generate-access-token",
                "--username",
                "sender",
                "--token-name",
                "setup",
                "--scopes",
                "write:user,write:repository",
                "--raw",
            )
            .decode()
            .strip()
            .splitlines()[-1]
        )
        service = subprocess.Popen(
            [*command, "web"], cwd=directory, env=env, stdout=log, stderr=log
        )
        try:
            for _ in range(160):
                if service.poll() is not None:
                    raise RuntimeError("Gitea failed to start")
                try:
                    if httpx.get(origin + "/api/v1/version", trust_env=False, timeout=1).is_success:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.12)
            else:
                raise RuntimeError("Gitea timeout")
            yield origin, users
        finally:
            service.terminate()
            service.wait(timeout=35)


@contextmanager
def provision(directory, root, base, branch):
    with server(directory) as (origin, users):
        path = "/repos/sender/trial"
        with httpx.Client(
            base_url=origin + "/api/v1",
            headers={"Authorization": "token " + users["setup"]},
            trust_env=False,
        ) as setup_api:
            setup_api.post(
                "/user/repos", json={"name": "trial", "private": True, "default_branch": branch}
            ).raise_for_status()
            setup_api.put(
                path + "/collaborators/auditor", json={"permission": "read"}
            ).raise_for_status()
        sender = Gitea(origin + "/sender/trial", users["sender"])
        with (
            sender.api,
            httpx.Client(
                base_url=origin + "/api/v1",
                headers={"Authorization": "token " + users["auditor"]},
                trust_env=False,
            ) as audit,
        ):
            assert audit.get(path).raise_for_status().json()["permissions"] == {
                "pull": True,
                "push": False,
                "admin": False,
            }
            sender.send(
                root, {"forge": sender.identity(), "ref": "refs/heads/" + branch, "commit": base}
            )
            yield sender, audit


@pytest.mark.skipif(not os.getenv("RUNTIME_TEST_GITEA"), reason="Needs a Gitea executable")
def test_live_gitea(tmp_path, monkeypatch):
    root, base, initial, run = setup(tmp_path)
    local = plan(root, run, initial)
    commit = _apply(local, local["digest"])["commit"]
    with provision(tmp_path / "gitea", root, base, git(root, "branch", "--show-current")) as (
        sender,
        audit,
    ):
        reader = Gitea(sender.repository, audit.headers["Authorization"].split()[-1])
        with reader.api, pytest.raises(SnapshotError, match="forge_policy"):
            reader.execute(local, None)
        proposal = sender.execute(local, None)
        op = proposal["digest"]
        target = proposal["review"]
        assert sender.token not in str(proposal)
        assert sender.refs(root, target) == (base, None)
        # An intervening publisher wins even if our proposed update could fast-forward.
        occupied = "refs/heads/race"
        sender.send(root, {**target, "ref": occupied, "commit": base})
        with pytest.raises(subprocess.CalledProcessError):
            sender.send(root, {**target, "ref": occupied})
        assert sender.refs(root, {**target, "ref": occupied}) == (base, base)
        assert sender.refs(root, target) == (base, None)
        with pytest.raises(SnapshotError, match="approval_mismatch"):
            sender.execute(local, local["digest"])

        def no_reply(*args):
            send(*args)
            raise TimeoutError

        send = sender.send
        monkeypatch.setattr(sender, "send", no_reply)
        with pytest.raises(TimeoutError):
            sender.execute(local, op)
        ack = sender.execute(local, op)
        assert ack["state"] == "published" and ack["current"] == commit
        assert sender.execute(local, op) == ack
        review = sender.execute(local, None, op)["digest"]
        with pytest.raises(SnapshotError, match="wrong_operation"):
            sender.execute(local, op, op)
        assert audit.get(sender.path + "/pulls").raise_for_status().json() == []
        post = sender.api.post

        def interrupted(*args, **kwargs):
            created = post(*args, **kwargs).raise_for_status()
            assert created.json()["number"] == 1
            raise TimeoutError

        monkeypatch.setattr(sender.api, "post", interrupted)
        with pytest.raises(TimeoutError):
            sender.execute(local, review, op)
        result = sender.execute(local, review, op)
        assert result["state"] == "review_open", result
        assert sender.execute(local, review, op) == result
        assert result["pull"]["number"] == 1
        pulls = audit.get(sender.path + "/pulls").raise_for_status().json()
        assert len(pulls) == 1
        assert pulls[0]["head"]["sha"] == commit and pulls[0]["base"]["sha"] == base
        files = audit.get(sender.path + "/pulls/1/files").raise_for_status().json()
        assert {item["filename"] for item in files} == {"old", "lib/result.txt", "script"}

        denied = audit.post(sender.path + "/pulls/1/merge", json={"Do": "merge"})
        assert denied.status_code == 405 and "not allowed" in denied.json()["message"]
        assert audit.get(sender.path + "/pulls/1").raise_for_status().json()["merged"] is False
        assert sender.refs(root, target) == (base, commit)
        sender.api.patch(sender.path + "/pulls/1", json={"state": "closed"}).raise_for_status()
        closed = sender.execute(local, review, op)
        assert closed["state"] == "review_closed" and closed["pull"]["number"] == 1
        sender.api.patch(
            sender.path + "/pulls/1", json={"body": "changed independently"}
        ).raise_for_status()
        assert sender.execute(local, review, op)["state"] == "unknown"
        assert (
            len(
                audit.get(sender.path + "/pulls", params={"state": "all"}).raise_for_status().json()
            )
            == 1
        )
        created = (
            post(sender.path + "/pulls", json=sender.prepare(local, op)["review"]["request"])
            .raise_for_status()
            .json()
        )
        assert created["number"] == 2
        old = sender.receipt(root, review)
        print("lookup after first request edited and replacement opened", old["state"], old["pull"])
        assert old["state"] == "unknown" and old["recorded_pull"] == {"number": 1, "id": 1}
        assert sender._find(sender.prepare(local, op)["review"]) is None
        assert sender.refs(root, target) == (base, commit)


@pytest.mark.parametrize(
    "url",
    [
        "http://public.example/repo/name",
        "https://user@host/repo/name",
        "https://host/../repo",
        "https://host/path/a?x=1",
        "http://127.0.0.1:20/name/project/#fragment",
    ],
)
def test_register_only_a_repo(url):
    with pytest.raises(SnapshotError, match="invalid_forge_settings"):
        Gitea(url, "token")
