"""One operator stop fences the session before any guest cleanup."""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_workspace import db, grant, proposal, setup_run  # noqa: F401

from polyagent_runtime import executor as backend
from polyagent_runtime.storage import StorageError


def test_close_and_retry(db):  # noqa: F811
    store, owner, sid = db
    rid = store.enqueue(owner, sid, "unsafe", "old", "agent")
    with pytest.raises(StorageError, match="not_found"):
        store.emergency_stop(("other", owner[1]), sid, "incident")
    assert store.get_run(owner, rid)["status"] == "queued"
    other = store.create_session(owner)
    allowed = store.enqueue(owner, other, "safe", "new", "agent")
    first = store.emergency_stop(owner, sid, "stop-1")
    assert first["fenced"] and first["cancelled"] == rid
    assert first["worker"] == "no_lease" and first["guest"] == "none_pending"
    assert store.emergency_stop(owner, sid, "retry") == first
    store.migrate()
    with store._transaction("worker", owner) as conn:
        assert (
            conn.execute("SELECT status FROM runs WHERE id=%s", (rid,)).fetchone()["status"]
            == "cancelled"
        )
        log = conn.execute(
            "SELECT kind FROM events WHERE run_id=%s ORDER BY seq", (rid,)
        ).fetchall()
        assert [row["kind"] for row in log] == ["run.queued", "run.cancelled"]
    with pytest.raises(StorageError):
        store.get_run(owner, rid)
    with pytest.raises(StorageError):
        store.enqueue(owner, sid, "again", "new", "agent")
    assert store.claim("worker", 60, "agent")["id"] == allowed
    assert store.claim("worker", 60, "agent") is None
    with store.trace_delivery(rid, sid, 0, "http://jaeger:4318/v1/traces") as permitted:
        assert not permitted


def test_inflight_admission(db):  # noqa: F811
    store, owner, sid = db
    with ThreadPoolExecutor(max_workers=1) as pool:
        with store._transaction("api", owner) as tx:
            rid = store.enqueue(owner, sid, "held", "opening", "agent", admission=tx)
            stop = pool.submit(store.emergency_stop, owner, sid, "closing")
            with store._transaction("worker") as monitor:
                end = time.monotonic() + 3
                while time.monotonic() < end and not stop.done():
                    if monitor.execute("""SELECT 1 FROM pg_locks WHERE locktype='advisory' AND
                        classid=hashtext('polyagent.owner')::oid AND NOT granted""").fetchone():
                        break
                    time.sleep(0.01)
                else:
                    pytest.fail("stop did not wait for admission")
        assert stop.result(timeout=5)["cancelled"] == rid
    assert store.claim("worker", 60, "agent") is None


@pytest.mark.parametrize("lost", [False, True])
def test_stop_guest(db, lost):  # noqa: F811
    if not os.getenv("RUNTIME_TEST_KVM_IMAGE"):
        pytest.skip("requires KVM")
    store, owner, sid = db
    rid, generation = setup_run(db)
    job = grant(
        db,
        rid,
        generation,
        proposal("open_terminal", {"argv": ["sleep", "60"], "rows": 24, "columns": 80}),
    )
    gid = int(os.environ["RUNTIME_TEST_KVM_GID"])
    executor = backend.Executor(store.workspace_image, gid)
    code = """
import os,json,sys
from polyagent_runtime.executor import Executor
from polyagent_runtime.storage import Store,StorageError
rid,generation,call=json.load(sys.stdin)
executor=Executor(os.environ["RUNTIME_TEST_KVM_IMAGE"],int(os.environ["RUNTIME_TEST_KVM_GID"]))
store=Store(os.environ["TEST_DATABASE_URL"],workspace_image=executor.image)
try:
    store.execute_workspace(rid,generation,call,executor)
except (StorageError,ValueError):
    sys.exit(2)
"""
    child = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, text=True)
    try:
        json.dump([rid, job["generation"], job["approved"]], child.stdin)
        child.stdin.close()
        end = time.monotonic() + 28
        while not any(e["kind"] == "terminal.ready" for e in store.events(owner, rid)):
            assert child.poll() is None and time.monotonic() < end
            time.sleep(0.12)
        with store._transaction("worker", owner) as tx:
            slot = tx.execute("SELECT * FROM guests WHERE run_id=%s", (rid,)).fetchone()
        cid = slot["container_id"]
        assert backend._present(cid) == cid
        print("terminal active", rid, cid)
        if lost:
            child.kill()
            assert child.wait(timeout=10) < 0
            result = store.emergency_stop(owner, sid, "incident-37")
            assert result["fenced"] and result["guest"] == "unconfirmed"
            assert backend._present(cid) == cid
            with pytest.raises(StorageError):
                store.enqueue(owner, sid, "try", "recover", "agent")
            print("fenced, no executor", result)
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
            "DATABASE_URL": store.dsn,
            "RUNTIME_KVM_IMAGE": executor.image,
            "RUNTIME_KVM_GID": str(gid),
        }
        result = subprocess.run(
            ["polyagent-runtime", "emergency-stop", *owner, sid, "--incident", "incident-37"],
            check=False,
            env=env,
            capture_output=True,
            text=True,
            timeout=45,
        )
        print("stop command", result.returncode, result.stdout, result.stderr)
        assert result.returncode == 2
        body = json.loads(result.stdout)
        assert body["fenced"] and body["cancelled"] == rid and body["worker"] == "unconfirmed"
        if not lost:
            assert child.wait(timeout=10) != 0
        assert body["guest"] in {"reclaimed", "none_pending"}
        assert not backend._present(cid)
        with pytest.raises(StorageError):
            store.renew(rid, job["generation"], 60)
        with store._transaction("worker", owner) as tx:
            assert tx.execute("SELECT released_at FROM guests WHERE run_id=%s", (rid,)).fetchone()[
                "released_at"
            ]
            assert not tx.execute(
                "SELECT FROM events WHERE run_id=%s AND kind='tool.completed'", (rid,)
            ).fetchone()
        print("guest absent, release observed, late renewal denied")
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
        store.emergency_stop(owner, sid, "cleanup", executor)


def test_lease_expiry_does_not_reopen_or_probe(db):  # noqa: F811
    store, owner, sid = db
    rid = store.enqueue(owner, sid, "pending", "research", "agent")
    job = store.claim("worker", 2, "agent")
    assert job["id"] == rid
    with store.model_probe({}, run_id=rid) as governed:
        assert not governed
    first = store.emergency_stop(owner, sid, "no-further-use")
    assert first["worker"] == "unconfirmed"
    with pytest.raises(StorageError, match="conflict"), store.model_probe({}, run_id=rid):
        pytest.fail("model probe admitted after stop")
    time.sleep(2.1)
    retry = store.emergency_stop(owner, sid, "retry")
    assert retry == {**first, "worker": "lease_elapsed"}
    print("lease elapsed", retry)
    assert store.claim("other", 10, "agent") is None
    with pytest.raises(StorageError):
        store.renew(rid, job["generation"], 30)
