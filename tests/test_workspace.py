"""Exercise the API, worker and PostgreSQL with scripted model responses."""

import json
import os
from secrets import token_urlsafe
from uuid import uuid4

import psycopg
import pytest
from fake_inference import FakeInference, text, tool_call
from fastapi.testclient import TestClient

from polyagent_runtime.api import Principal, create_app
from polyagent_runtime.executor import Executor
from polyagent_runtime.gateway import Gateway
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import StorageError, Store
from polyagent_runtime.workspace import POLICY

KEY = "test-gateway"
IMAGE = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
TEST = """import unittest
from maths import add

class TestAdd(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)
    def test_negative(self):
        self.assertEqual(add(-2, 1), -1)
"""
SEED = {"test_maths.py": TEST}
COMMAND = {"argv": ["python", "-m", "unittest", "-v"]}


def change(kind, path, before="", after=""):
    return {"kind": kind, "path": path, "before": before, "after": after}


def proposal(name, args):
    return {"id": str(uuid4()), "policy": POLICY, "name": name, "args": args}


def scripted(name, args):
    return tool_call(json.dumps(args), name=name, pieces=3)


@pytest.fixture
def db():
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Requires an isolated PostgreSQL test database")
    store = Store(dsn, workspace_image=os.getenv("RUNTIME_TEST_KVM_IMAGE", IMAGE))
    store.migrate()
    store.check(worker=True)
    owner = (uuid4().hex, "author")
    session = store.create_session(owner)
    yield store, owner, session
    with store._transaction("api", owner) as conn:
        live = conn.execute(
            "SELECT id FROM runs WHERE status IN ('queued','running','awaiting_approval')"
        ).fetchall()
    for run in live:
        store.cancel(owner, run["id"])


def setup_run(db, tree=SEED, step_limit=1):
    store, owner, session = db
    store.put_workspace(owner, session, tree, 0)
    run = store.enqueue(
        owner, session, "id", "fix", "agent", workspace=True, max_tool_calls=step_limit
    )
    job = store.claim("first", 60, "agent")
    assert job["id"] == run
    return run, job["generation"]


def grant(db, run, generation, call):
    store, owner, _ = db
    store.request_approval(run, generation, call, 60)
    approval = store.get_run(owner, run)["approval"]
    store.decide(owner, approval["id"], approval["digest"], True, "reviewer")
    return store.claim("second", 60, "agent")


def test_workspace_requires_explicit_run_and_compatible_worker(db):
    store, owner, sid = db
    disabled = Store(store.dsn)
    with pytest.raises(StorageError, match="workspace_disabled"):
        disabled.enqueue(owner, sid, "first", "test", "agent", workspace=True)
    with pytest.raises(StorageError, match="workspace_disabled"):
        store.enqueue(owner, sid, "first", "test", "demo", workspace=True)
    run = store.enqueue(owner, sid, "first", "test", "agent", workspace=True)
    with pytest.raises(StorageError, match="conflict"):
        store.enqueue(owner, sid, "first", "test", "agent")
    assert disabled.claim("regular", 60, "agent") is None
    assert Store(store.dsn, workspace_image=OTHER).claim("wrong", 60, "agent") is None
    with pytest.raises(StorageError, match="conflict"):
        store.put_workspace(owner, sid, SEED, 0)
    assert store.claim("compatible", 60, "agent")["id"] == run
    store.cancel(owner, run)
    with pytest.raises(ValueError, match="executor disagree"):
        Worker(store, object(), "agent", executor=Executor(OTHER, 991))
    with pytest.raises(ValueError, match="separate agent worker"):
        create_app(
            store,
            [Principal(tenant="trial", user="user", token=token_urlsafe(), id="id")],
            object(),
            mode="agent",
        )


def test_workspace_versions_and_owner_isolation(db):
    store, owner, sid = db
    assert store.workspace(owner, sid)["files"] == {}
    for bad in (
        {"a": "text", "a/b": "text"},
        {"../file": "x"},
        {"a/.git/HEAD": "ref"},
        {"k": "password=private"},
    ):
        with pytest.raises(StorageError):
            store.put_workspace(owner, sid, bad, 0)
    store.put_workspace(owner, sid, SEED, 0)
    for other in ((owner[0], "other"), ("other", owner[1])):
        with pytest.raises(StorageError, match="not_found"):
            store.workspace(other, sid)
        with pytest.raises(StorageError, match="not_found"):
            store.put_workspace(other, sid, {}, 1)
        with store._transaction("api", other) as conn:
            assert not conn.execute(
                "SELECT files FROM workspace_revisions WHERE session_id=%s", (sid,)
            ).fetchone()
    with (
        pytest.raises(psycopg.errors.InsufficientPrivilege),
        store._transaction("approver", owner) as conn,
    ):
        conn.execute("SELECT files FROM workspace_revisions")
    with (
        pytest.raises(psycopg.errors.InsufficientPrivilege),
        store._transaction("worker", owner) as conn,
    ):
        conn.execute("UPDATE workspace_revisions SET files='{}' WHERE session_id=%s", (sid,))
    with pytest.raises(StorageError, match="conflict"):
        store.put_workspace(owner, sid, {}, 0)
    store.put_workspace(owner, sid, {"other": "new"}, 1)
    store.put_workspace(owner, sid, store.workspace(owner, sid, 1)["files"], 2)
    assert store.workspace(owner, sid)["files"] == SEED
    assert store.workspace(owner, sid, 2)["files"] == {"other": "new"}


def test_rejected_or_conflicting_atomic_patch(db):
    store, owner, sid = db
    tree = {"maths": "aaa", "AGENTS.md": "rules"}
    run, generation = setup_run(db, tree)
    for change2, reason in (
        (change("move", "maths", after="dir/CLAUDE.md"), "protected_path"),
        (change("delete", "AGENTS.md"), "protected_path"),
        (change("replace", "maths", "aa", "a"), "patch_conflict"),
        (change("replace", "maths", "missing", "ok"), "patch_conflict"),
        (change("move", "maths", after="../bad"), "invalid_workspace"),
    ):
        call = proposal(
            "workspace_patch", {"changes": [change("create", "ok", after="ok"), change2]}
        )
        with pytest.raises(StorageError, match=reason):
            store.request_approval(run, generation, call, 60)
    assert store.workspace(owner, sid)["files"] == tree
    patch = proposal("workspace_patch", {"changes": [change("delete", "maths")]})
    store.request_approval(run, generation, patch, 60)
    pending = store.get_run(owner, run)["approval"]
    assert pending["effect"] == "edit" and pending["call"]["changes"]["maths"]["after"] is None
    with pytest.raises(StorageError, match="conflict"):
        Store(store.dsn, workspace_image=OTHER).decide(
            owner, pending["id"], pending["digest"], True, "a"
        )
    store.decide(owner, pending["id"], pending["digest"], False, "a")
    assert store.get_run(owner, run)["status"] == "cancelled"
    assert store.workspace(owner, sid)["files"] == tree


def test_patch_replay_applies_once(db):
    store, owner, sid = db
    run, generation = setup_run(db, {"a": "one", "b": "two"})
    changes = [
        change("move", "a", after="lib/a"),
        change("delete", "b"),
        change("create", "c", after="new"),
    ]
    job = grant(db, run, generation, proposal("workspace_patch", {"changes": changes}))
    call = job["approved"]
    executor = Executor(store.workspace_image, 991)
    with pytest.raises(StorageError, match="conflict"):
        store.execute_workspace(run, job["generation"], {**call, "args": {"changes": []}}, executor)
    for _ in range(2):
        result = store.execute_workspace(run, job["generation"], call, executor)
        assert result["published"] == {"digest": call["next_sha256"], "version": 2}
    assert store.workspace(owner, sid)["files"] == {"lib/a": "one", "c": "new"}
    assert len([e for e in store.events(owner, run) if e["kind"] == "tool.completed"]) == 1
    store.finish(run, job["generation"], "patched", None)
    assert store.history(owner, sid, "agent") == []


def test_interrupted_command_is_never_resent(db):
    store, owner, _ = db
    run, generation = setup_run(db)
    job = grant(db, run, generation, proposal("run_command", COMMAND))
    launches = []

    class Lost:
        image = store.workspace_image

        def run(self, tree, argv, *, before_start, check):
            before_start()
            launches.append(argv)
            raise ConnectionError("interrupted")

    with pytest.raises(ConnectionError):
        store.execute_workspace(run, job["generation"], job["approved"], Lost())
    with store._transaction("worker", owner) as conn:
        conn.execute("UPDATE runs SET lease_until=clock_timestamp() WHERE id=%s", (run,))
    with FakeInference(KEY) as fake:
        assert Worker(store, Gateway(fake.url, "local-agent", KEY), "agent", executor=Lost()).once()
        assert not fake.requests
    assert launches == [COMMAND["argv"]]
    state = store.get_run(owner, run)
    assert state["error"] == "command_unresolved"
    assert state["unconfirmed_command"]["call_id"] == job["approved"]["id"]
    assert [e["kind"] for e in store.events(owner, run) if e["kind"].startswith("tool.")] == [
        "tool.started"
    ]


def test_approved_edit_test_repair_and_retest(db):
    if not os.getenv("RUNTIME_TEST_KVM_IMAGE"):
        pytest.skip("Set RUNTIME_TEST_KVM_IMAGE and RUNTIME_TEST_KVM_GID on a trusted host")
    store, owner, sid = db
    agent = Principal(
        tenant=owner[0], user=owner[1], id="review", token=token_urlsafe(), approve=True
    )
    token = {"Authorization": "Bearer " + agent.token.get_secret_value()}
    executor = Executor(store.workspace_image, int(os.environ["RUNTIME_TEST_KVM_GID"]))
    plan = [
        ("workspace_list", {"query": "test_add", "offset": 0}),
        ("workspace_read", {"path": "test_maths.py", "offset": 0}),
        (
            "workspace_patch",
            {"changes": [change("create", "maths.py", after="def add(a,b): return a-b\n")]},
        ),
        ("run_command", COMMAND),
        ("workspace_patch", {"changes": [change("replace", "maths.py", "a-b", "a+b")]}),
        ("run_command", COMMAND),
    ]
    replies = [scripted(name, args) for name, args in plan] + [text("Fixed")]
    with FakeInference(KEY, replies=replies) as fake:
        gateway = Gateway(fake.url, "local-agent", KEY)
        app = create_app(store, [agent], gateway, mode="agent", embedded_worker=False)
        url = f"/sessions/{sid}"
        with TestClient(app, headers=token) as client:
            assert (
                client.put(url + "/workspace", json={"files": SEED, "if_version": 0}).json()[
                    "version"
                ]
                == 1
            )
            response = client.post(
                url + "/runs",
                headers={"Idempotency-Key": "repair"},
                json={"prompt": "fix and test", "workspace": True, "max_tool_calls": len(plan)},
            )
            run = response.json()["id"]

            def step():
                fresh = Store(store.dsn, workspace_image=executor.image)
                assert Worker(fresh, gateway, "agent", executor=executor).once()
                return client.get("/runs/" + run).json()

            for i, (name, args) in enumerate(plan, 1):
                state = step()
                assert state["status"] == "awaiting_approval", state
                approval = state["approval"]
                assert approval["step"] == i
                assert approval["call"]["name"] == name and approval["call"]["args"] == args
                assert approval["call"]["image"] == executor.image
                assert len(fake.requests) == i
                assert (
                    approval["call"]["workspace_sha256"]
                    == client.get(url + "/workspace").json()["digest"]
                )
                if i == 5:
                    assert "AssertionError" in fake.requests[-1]["messages"][-1]["content"]
                decision = client.post(
                    "/approvals/" + approval["id"] + "/decision",
                    json={"digest": approval["digest"], "approve": True},
                )
                assert decision.status_code == 204, decision.text
            final = step()
            assert final["result"] == "Fixed" and final["unconfirmed_command"] is None
            assert (
                client.get(url + "/workspace?version=2")
                .json()["files"]["maths.py"]
                .endswith("a-b\n")
            )
            assert client.get(url + "/workspace").json()["files"] == {
                **SEED,
                "maths.py": "def add(a,b): return a+b\n",
            }
    assert fake.requests[-1]["tool_choice"] == "none"
    for request in fake.requests:
        assert not request["parallel_tool_calls"] and all(
            t["function"]["strict"] for t in request["tools"]
        )
    events = store.events(owner, run)
    receipts = [e["data"]["result"] for e in events if e["kind"] == "tool.completed"]
    assert receipts[0]["matches"][0]["line"] == 5 and receipts[1]["text"] == TEST
    commands = [r["command"] for r in receipts if "command" in r]
    assert [c["code"] for c in commands] == [1, 0]
    assert "Ran 2 tests" in commands[1]["stderr"]
    assert [e["data"]["input_sha256"] for e in events if e["kind"] == "tool.started"] == [
        c["input_sha256"] for c in commands
    ]
    assert commands[0]["input_sha256"] != commands[1]["input_sha256"]


def test_cancel_after_preflight_prevents_dispatch(db):
    store, owner, _ = db
    run, generation = setup_run(db)
    job = grant(db, run, generation, proposal("run_command", COMMAND))

    class Delayed:
        image = store.workspace_image

        def run(self, tree, argv, *, before_start, check):
            store.cancel(owner, run)
            before_start()
            pytest.fail("cancelled command launched")

    with pytest.raises(StorageError, match="conflict"):
        store.execute_workspace(run, job["generation"], job["approved"], Delayed())
    assert not any(e["kind"].startswith("tool.") for e in store.events(owner, run))


def test_cancel_during_real_guest_cleans_up(db, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor

    from polyagent_runtime import executor as backend

    if not os.getenv("RUNTIME_TEST_KVM_IMAGE"):
        pytest.skip("Requires KVM")
    store, owner, _ = db
    run, generation = setup_run(db)
    job = grant(db, run, generation, proposal("run_command", {"argv": ["sleep", "60"]}))
    executor = Executor(store.workspace_image, int(os.environ["RUNTIME_TEST_KVM_GID"]))
    docker = backend._docker
    containers = []

    def observe(*args):
        reply = docker(*args)
        if args[0] == "create":
            containers.append(reply)
        return reply

    monkeypatch.setattr(backend, "_docker", observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            store.execute_workspace, run, job["generation"], job["approved"], executor
        )
        until = time.monotonic() + 20
        while (
            not containers
            or docker("inspect", "--format", "{{.State.Running}}", containers[0]) != "true"
        ):
            assert time.monotonic() < until and not future.done()
            time.sleep(0.1)
        time.sleep(2)
        assert not future.done()
        store.cancel(owner, run)
        with pytest.raises(StorageError, match="conflict"):
            future.result(timeout=12)
    assert not docker("ps", "-aq", "--filter", "id=" + containers[0])
    assert store.get_run(owner, run)["status"] == "cancelled"
    assert [e["kind"] for e in store.events(owner, run) if e["kind"].startswith("tool.")] == [
        "tool.started"
    ]


def test_real_guest_loss_before_receipt_and_recovery_after_receipt(db, monkeypatch):
    if not os.getenv("RUNTIME_TEST_KVM_IMAGE"):
        pytest.skip("Requires KVM")
    store, owner, sid = db
    executor = Executor(store.workspace_image, int(os.environ["RUNTIME_TEST_KVM_GID"]))
    run, generation = setup_run(db)
    job = grant(db, run, generation, proposal("run_command", {"argv": ["cat", "test_maths.py"]}))
    append = store._append

    def lose_result(conn, row, kind, data):
        append(conn, row, kind, data)
        if kind == "tool.completed":
            assert data["result"]["command"]["stdout"] == TEST
            raise ConnectionError("lost before commit")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_append", lose_result)
        with pytest.raises(ConnectionError):
            store.execute_workspace(run, job["generation"], job["approved"], executor)

    def reclaim(run):
        with store._transaction("worker", owner) as conn:
            conn.execute("UPDATE runs SET lease_until=clock_timestamp() WHERE id=%s", (run,))
        return store.claim("fresh", 60, "agent")

    fresh = reclaim(run)
    with pytest.raises(StorageError, match="command_unresolved"):
        store.execute_workspace(run, fresh["generation"], fresh["approved"], executor)
    store.fail(run, fresh["generation"], "command_unresolved")
    assert [e["kind"] for e in store.events(owner, run) if e["kind"].startswith("tool.")] == [
        "tool.started"
    ]
    run = store.enqueue(owner, sid, "fresh", "test", "agent", workspace=True)
    job = store.claim("initial", 60, "agent")
    job = grant(
        db, run, job["generation"], proposal("run_command", {"argv": ["cat", "test_maths.py"]})
    )
    result = store.execute_workspace(run, job["generation"], job["approved"], executor)
    assert result["command"]["stdout"] == TEST
    fresh = reclaim(run)
    monkeypatch.setattr(Executor, "run", lambda *a, **kw: pytest.fail("command repeated"))
    assert store.execute_workspace(run, fresh["generation"], fresh["approved"], executor) == result
    assert [e["kind"] for e in store.events(owner, run) if e["kind"].startswith("tool.")] == [
        "tool.started",
        "tool.completed",
    ]


def test_sensitive_output_is_withheld_before_storage_and_replay(db):
    store, owner, _ = db
    run, generation = setup_run(db)
    job = grant(db, run, generation, proposal("run_command", COMMAND))

    class Output:
        image = store.workspace_image

        def run(self, tree, argv, *, before_start, check):
            before_start()
            return {
                "status": "exited",
                "code": 0,
                "stdout": "a" * 1500 + "password=test-marker" + "b" * 1500,
                "stderr": "details",
                "image": self.image,
                "input_sha256": job["approved"]["input_sha256"],
            }

    result = store.execute_workspace(run, job["generation"], job["approved"], Output())
    assert result["command"]["output_withheld"] and "stdout" not in result["command"]
    assert "test-marker" not in json.dumps(store.events(owner, run))


def test_workspace_rejected_before_approval_on_unavailable_tool_and_nul(db):
    store, owner, sid = db
    with FakeInference(KEY, replies=[scripted("run_command", COMMAND)] * 3) as fake:
        gateway = Gateway(fake.url, "local-agent", KEY)
        run = store.enqueue(owner, sid, "plain", "test", "agent")
        assert Worker(Store(store.dsn), gateway, "agent").once()
        assert store.get_run(owner, run)["error"] == "invalid_arguments"
        assert all(len(req["tools"]) == 1 for req in fake.requests)
    run, generation = setup_run(db)
    with pytest.raises(StorageError, match="invalid_arguments"):
        store.request_approval(
            run, generation, proposal("workspace_list", {"query": "bad\x00", "offset": 0}), 60
        )


def test_patch_and_receipt_rollback_together(db, monkeypatch):
    store, owner, sid = db
    run, generation = setup_run(db)
    changes = [
        change("create", "maths.py", after="x=1"),
        change("move", "maths.py", after="lib/math.py"),
    ]
    job = grant(db, run, generation, proposal("workspace_patch", {"changes": changes}))
    executor = Executor(store.workspace_image, 991)
    append = store._append

    def interrupt(conn, row, kind, data):
        append(conn, row, kind, data)
        if kind == "tool.completed":
            assert (
                conn.execute(
                    "SELECT max(version) AS v FROM workspace_revisions WHERE session_id=%s", (sid,)
                ).fetchone()["v"]
                == 2
            )
            raise ConnectionError("before commit")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_append", interrupt)
        with pytest.raises(ConnectionError):
            store.execute_workspace(run, job["generation"], job["approved"], executor)
    assert (
        store.workspace(owner, sid)["files"] == SEED and store.workspace(owner, sid)["version"] == 1
    )
    assert not any(e["kind"] == "tool.completed" for e in store.events(owner, run))
    result = store.execute_workspace(run, job["generation"], job["approved"], executor)
    assert result["published"]["version"] == 2
    assert store.workspace(owner, sid)["files"] == {**SEED, "lib/math.py": "x=1"}
    assert sum(e["kind"] == "tool.completed" for e in store.events(owner, run)) == 1


def test_missing_usage_exhausts_allowance_before_workspace_approval(db):
    from polyagent_runtime.storage import Limits

    store, owner, sid = db
    run = store.enqueue(
        owner, sid, "meter", "test", "agent", workspace=True, limits=Limits(tokens=16383)
    )
    executor = Executor(store.workspace_image, 991)
    with FakeInference(KEY, replies=[scripted("run_command", COMMAND)]) as fake:
        assert Worker(
            store, Gateway(fake.url, "local-agent", KEY), "agent", executor=executor
        ).once()
    state = store.get_run(owner, run)
    assert state["error"] == "token_limit" and state["approval"] is None
    assert (
        state["model_usage"]["reserved_tokens"] == 8192 and state["model_usage"]["unreported"] == 1
    )
    assert not any(e["kind"].startswith(("approval.", "tool.")) for e in store.events(owner, run))
