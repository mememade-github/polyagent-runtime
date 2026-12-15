"""One owner and requester scoped key reserves one initial session and run."""

import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_handoff import setup
from test_runtime import auth, person

from polyagent_runtime.api import create_app
from polyagent_runtime.gateway import Gateway
from polyagent_runtime.storage import Store


@pytest.fixture
def database():
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Needs isolated PostgreSQL")
    store = Store(dsn, workspace_image="sha256:" + "a" * 64)
    store.migrate()
    return store


def application(store, people):
    return create_app(
        store,
        people,
        Gateway("http://127.0.0.1:1/v1", "test", "trial-key"),
        mode="agent",
        embedded_worker=False,
    )


def test_atomic_start_and_replay(database, tmp_path):
    tenant = uuid4().hex
    sender = person(tenant, id="client")
    other = person(tenant, user="independent", id="client")
    outside = person(uuid4().hex, id="client")
    sibling = person(tenant, id="another")
    people = [sender, other, outside, sibling]
    _root, _base, snapshot, _run = setup(tmp_path)
    snapshot.pop("version")
    request = {
        "mode": "agent",
        "request": {"prompt": "read the workspace", "workspace": True},
        "initial": snapshot,
    }
    key = {"Idempotency-Key": "start"}
    with TestClient(application(database, people)) as client:

        def post(principal=sender, body=request):
            return client.post("/runs", headers={**auth(principal), **key}, json=body)

        result = post()
        assert result.status_code == 202, result.text
        receipt = result.json()
        run = receipt["id"]
        session = receipt["session_id"]
        stored = database.workspace(sender.owner, session)
        assert (
            stored["version"] == 1
            and stored["files"] == snapshot["files"]
            and stored["git_source"] == snapshot["git_source"]
        )
        assert post().json() == receipt
        altered = {**snapshot, "git_source": {**snapshot["git_source"], "commit": "1" * 40}}
        for mismatch in (
            {**request, "initial": altered},
            {**request, "initial": {"if_version": 0, "files": {"other": "data"}}},
            {**request, "mode": "demo"},
            {**request, "request": {**request["request"], "prompt": "different"}},
            {**request, "initial": {**snapshot, "if_version": 1}},
        ):
            assert post(body=mismatch).status_code == 409
        for p in (other, outside):
            assert client.get("/runs/" + run, headers=auth(p)).status_code == 404
            assert (
                client.get("/sessions/" + session + "/workspace", headers=auth(p)).status_code
                == 404
            )
        ids = {run}
        for p in (other, outside, sibling):
            response = post(p)
            assert response.status_code == 202
            ids.add(response.json()["id"])
            assert post(p).json() == response.json()
            database.cancel(p.owner, response.json()["id"])
        assert len(ids) == 4
        database.cancel(sender.owner, run)
        database.put_workspace(sender.owner, session, {"later": "unrelated"}, 1)
    with TestClient(application(database, people)) as client:
        assert post().json() == receipt
        assert database.workspace(sender.owner, session)["version"] == 2
        assert client.get("/runs/" + run, headers=auth(sender)).json()["status"] == "cancelled"


def test_concurrent_submissions(database):
    sender = person(uuid4().hex)
    wait = Barrier(6)
    headers = {**auth(sender), "Idempotency-Key": "concurrent"}
    content = {"mode": "agent", "request": {"prompt": "one run"}}
    with TestClient(application(database, [sender])) as client:

        def submit():
            wait.wait(10)
            response = client.post("/runs", json=content, headers=headers)
            assert response.status_code == 202, response.text
            return response.json()

        with ThreadPoolExecutor(max_workers=6) as pool:
            answers = [job.result() for job in [pool.submit(submit) for _ in range(6)]]
        assert all(item == answers[0] for item in answers)
        with database._transaction("api", sender.owner) as db:
            for table in ("sessions", "runs", "events"):
                assert db.execute("SELECT count(*) AS n FROM " + table).fetchone()["n"] == 1
        database.cancel(sender.owner, answers[0]["id"])


def test_failed_admission_rolls_back(database, monkeypatch):
    sender = person(uuid4().hex)
    body = {
        "mode": "agent",
        "request": {"prompt": "open", "workspace": True},
        "initial": {"if_version": 0, "files": {"input.txt": "new"}},
    }
    headers = {**auth(sender), "Idempotency-Key": "rollback"}
    with TestClient(application(database, [sender])) as client:

        def interrupt(*args):
            raise RuntimeError("lost before event")

        with monkeypatch.context() as patch:
            patch.setattr(Store, "_append", interrupt)
            with pytest.raises(RuntimeError, match="lost before event"):
                client.post("/runs", json=body, headers=headers)
        with database._transaction("api", sender.owner) as db:
            for table in ("sessions", "runs", "events", "workspace_revisions"):
                assert db.execute("SELECT count(*) AS n FROM " + table).fetchone()["n"] == 0
        accepted = client.post("/runs", json=body, headers=headers)
        assert accepted.status_code == 202
        database.cancel(sender.owner, accepted.json()["id"])


@pytest.mark.parametrize("end", ["http.disconnect", "http.request"])
def test_body_interruption_before_admission(database, end):
    caller = person(uuid4().hex)
    body = json.dumps({"mode": "agent", "request": {"prompt": "complete JSON"}}).encode()
    messages = iter([{"type": "http.request", "body": body, "more_body": True}, {"type": end}])
    sent = []

    async def receive():
        return next(messages)

    async def send(message):
        sent.append(message)

    headers = {
        "Content-Type": "application/json",
        "Content-Length": str(len(body) + 10),
        "Idempotency-Key": "first",
        **auth(caller),
    }
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/runs",
        "raw_path": b"/runs",
        "scheme": "http",
        "http_version": "1.1",
        "root_path": "",
        "query_string": b"",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    app = application(database, [caller])
    asyncio.run(app(scope, receive, send))
    assert sent[0]["status"] == 400 and json.loads(sent[1]["body"]) == {
        "detail": "incomplete_request"
    }
    with database._transaction("api", caller.owner) as db:
        assert not db.execute("SELECT id FROM sessions").fetchall()
    headers.pop("Content-Length")
    with TestClient(app) as client:
        retry = client.post("/runs", headers=headers, content=body)
        assert retry.status_code == 202
        database.cancel(caller.owner, retry.json()["id"])
