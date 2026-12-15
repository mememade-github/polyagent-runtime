"""Control-plane tests with PostgreSQL and a controlled launcher, plus optional KVM."""

import os
import secrets
from hashlib import sha256
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from polyagent_runtime.executor import ExecutionError, Executor, payload
from polyagent_runtime.git_snapshot import SnapshotError
from polyagent_runtime.release import Site, application


class Launcher:
    image = "sha256:" + "a" * 64
    kvm_gid = 1
    state = "daemon"
    started = 0
    mode = "normal"
    during = None

    def daemon_id(self):
        if not self.state:
            raise ExecutionError("daemon_unavailable")
        return self.state

    def run(self, files, argv, *, before_start, check):
        self.started += 1
        done = before_start("c" * 64, self.daemon_id())
        try:
            if self.during:
                self.during()
            check()
            if self.mode == "lost":
                raise TimeoutError()
            return {
                "status": "exited",
                "code": 0,
                "stdout_truncated": False,
                "stderr_truncated": False,
                "image": self.image,
                "input_sha256": sha256(payload(files, argv)).hexdigest(),
                "stdout": "data\n" if self.mode == "normal" else "different\n",
                "stderr": "",
            }
        finally:
            done()


@pytest.fixture
def database():
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Needs an isolated PostgreSQL test database")
    schema = "site_" + uuid4().hex
    with psycopg.connect(dsn) as db:
        db.execute(psycopg.sql.SQL("CREATE SCHEMA {}").format(psycopg.sql.Identifier(schema)))
    return psycopg.conninfo.make_conninfo(dsn, options="-c search_path=" + schema)


def candidate(site, source="print('data')"):
    return site.proposal(
        "deploy",
        bundle={
            "files": {"main.py": source},
            "entry": "main.py",
            "image": site.executor.image,
            "checks": [{"value": "test", "expected_stdout": "data\n"}],
        },
    )


def apply(site, plan):
    return site.apply(plan, plan["digest"])


@pytest.fixture
def site(database):
    app = Site(database, Launcher())
    key = secrets.token_urlsafe(48)
    app.initialize("site", 9841, key)
    return app, key


def test_replacement_and_rollback(site):
    app, key = site
    first = candidate(app)
    with pytest.raises(SnapshotError, match="approval_mismatch"):
        app.apply(first, "incorrect")
    assert not app.executor.started
    state = apply(app, first)
    assert state == apply(app, first) and app.executor.started == 1
    assert state["generation"] == 1
    bad = candidate(app, "print('different')")
    app.executor.mode = "bad"
    assert apply(app, bad)["state"] == "rejected"
    assert app.receipt(first["digest"])["active"] == first["digest"]
    unapproved = candidate(app, "print('other')")
    app.executor.mode = "normal"
    second = candidate(app, "print('data',end='\\n')")
    assert apply(app, second)["generation"] == 2
    with pytest.raises(SnapshotError, match="generation_changed"):
        apply(app, unapproved)
    with pytest.raises(SnapshotError, match="invalid_prior_release"):
        app.proposal("rollback", previous=bad["digest"])
    back = app.proposal("rollback", previous=first["digest"])
    with pytest.raises(SnapshotError, match="approval_mismatch"):
        app.apply(back, first["digest"])
    assert apply(app, back)["generation"] == 3
    with pytest.raises(SnapshotError, match="wrong_caller"):
        application(app, secrets.token_urlsafe(48))
    api, port = application(app, key)
    assert port == 9841
    with TestClient(api) as client:
        before = app.executor.started
        assert client.post("/invoke/3", json={"value": "x"}).status_code == 401
        for headers in (
            [("Authorization", "Bearer wrong")],
            [("Authorization", "Bearer " + key)] * 2,
        ):
            assert client.post("/invoke/3", json={"value": "x"}, headers=headers).status_code == 401
        client.headers["Authorization"] = "Bearer " + key
        malformed = client.post(
            "/invoke/3",
            content='{"value":"x","value":"y"}',
            headers={"Content-Type": "application/json"},
        )
        assert malformed.status_code == 422
        assert client.post("/invoke/2", json={"value": "x"}).status_code == 409
        assert client.post("/invoke/3", json={"value": "x", "argv": "x"}).status_code == 422
        assert app.executor.started == before
        response = client.post("/invoke/3", json={"value": "x"})
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["text"] == "data\n"
        assert app.executor.started == before + 1
        assert apply(app, app.proposal("stop"))["state"] == "stopped"
        assert client.post("/invoke/3", json={"value": "x"}).status_code == 409


def test_lost_guest_does_not_repeat(site):
    app, _ = site
    first = candidate(app)
    app.executor.mode = "lost"
    with pytest.raises(TimeoutError):
        apply(app, first)
    result = apply(app, first)
    assert result["state"] == "unconfirmed" and not result["active"] and app.executor.started == 1


def test_stop_racing_probe_and_wrong_daemon(site):
    app, _ = site
    first = candidate(app)
    app.executor.state = "other"
    with pytest.raises(SnapshotError, match="target_changed"):
        apply(app, first)
    app.executor.state = "daemon"

    def revoke():
        with pytest.raises(SnapshotError, match="busy"):
            apply(app, candidate(app, "another"))
        assert apply(app, app.proposal("stop"))["generation"] == 1

    app.executor.during = revoke
    with pytest.raises(SnapshotError, match="generation_changed"):
        apply(app, first)
    assert app.receipt(first["digest"])["active"] is None
    app.executor.during = None
    active = apply(app, candidate(app))
    app.executor.state = None
    assert apply(app, app.proposal("stop"))["state"] == "stopped"
    assert app.receipt(active["operation"])["active"] is None


def test_real_deployment(database):
    image = os.getenv("RUNTIME_TEST_KVM_IMAGE")
    if not image:
        pytest.skip("Needs a trusted KVM launcher image")
    app = Site(database, Executor(image, int(os.environ["RUNTIME_TEST_KVM_GID"])))
    key = secrets.token_urlsafe(48)
    app.initialize("test", 9850, key)
    program = "import sys,os\nassert 'RUNTIME_RELEASE_KEY' not in os.environ\nprint('data' if sys.argv[1]=='test' else int(sys.argv[1])+4)"
    first = candidate(app, program)
    assert apply(app, first)["state"] == "activated"
    with TestClient(application(app, key)[0], headers={"Authorization": "Bearer " + key}) as client:
        assert client.post("/invoke/1", json={"value": "7"}).json()["text"] == "11\n"
    with app.connect() as db:
        assert db.execute("SELECT guest FROM release_site").fetchone()["guest"] is None
