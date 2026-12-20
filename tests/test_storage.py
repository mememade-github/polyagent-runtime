"""Use a dedicated PostgreSQL test database with no live workers."""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from polyagent_runtime.planning import Assignment, PlanControl, PlanRevision
from polyagent_runtime.storage import Limits, StorageError, Store, _binding

PATH = "/memories/note.txt"
CALL = {"id": "call", "name": "read_document", "path": PATH, "version": 1, "policy": "read-v1"}


@pytest.fixture(scope="module")
def store():
    dsn = os.environ.get("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set TEST_DATABASE_URL for PostgreSQL integration tests")
    db = Store(dsn)
    db.migrate()
    db.migrate()
    db.check(worker=True)
    return db


@pytest.fixture
def owner(store):
    identity = (str(uuid4()), str(uuid4()))
    yield identity
    # Isolate subsequent queue tests even after an assertion failure.
    with store._transaction("api", identity) as db:
        pending = db.execute(
            "SELECT id FROM runs WHERE status IN ('queued','running','awaiting_approval')"
        ).fetchall()
    for row in pending:
        store.cancel(identity, row["id"])


def pending_read(store, owner, ttl=60):
    store.put_memory(owner, PATH, "private", 0)
    session = store.create_session(owner)
    run = store.enqueue(owner, session, "key", f"read {PATH}@1", "demo")
    job = store.claim("first", 60, "demo")
    assert job["id"] == run and job["owner"] == owner and job["approved"] is None
    store.request_approval(run, job["generation"], CALL, ttl)
    return run, store.get_run(owner, run)["approval"]


def test_readiness_checks_only_the_roles_a_command_uses(store, monkeypatch):
    # Use a transaction-local test identity, without changing the bootstrap login.
    connect = psycopg.connect
    with connect(store.dsn) as db:
        if db.execute("SHOW is_superuser").fetchone()[0] != "on":
            pytest.skip("SET SESSION AUTHORIZATION requires a test superuser")
    granted = []

    @contextmanager
    def login(dsn, **kwargs):
        with connect(dsn, **kwargs) as db, db.transaction(force_rollback=True):
            name = psycopg.sql.Identifier("test_" + uuid4().hex)
            db.execute(psycopg.sql.SQL("CREATE ROLE {} NOLOGIN").format(name))
            roles = psycopg.sql.SQL(", ").join(map(psycopg.sql.Identifier, granted))
            db.execute(psycopg.sql.SQL("GRANT {} TO {}").format(roles, name))
            db.execute(psycopg.sql.SQL("SET SESSION AUTHORIZATION {}").format(name))
            yield db

    monkeypatch.setattr(psycopg, "connect", login)
    # serve --external-worker
    granted[:] = ["polyagent_api", "polyagent_approver"]
    store.check()
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        store.check(worker=True)
    # work
    granted[:] = ["polyagent_worker"]
    store.check(worker=True, api=False)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        store.check()


def test_owner_and_database_roles(store, owner):
    run, approval = pending_read(store, owner)
    for other in [(owner[0], "other"), ("other", owner[1])]:
        with pytest.raises(StorageError, match="not_found"):
            store.events(other, run)
        with pytest.raises(StorageError, match="not_found"):
            store.decide(other, approval["id"], approval["digest"], True, by="reader")
        with pytest.raises(StorageError, match="not_found"):
            store.read_memory(other, PATH)
        with store._transaction("api", other) as db:
            assert db.execute("SELECT * FROM runs").fetchall() == []
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                db.execute("INSERT INTO sessions(tenant_id,user_id) VALUES (%s,%s)", owner)

    with store._transaction("api") as db:
        assert not db.execute("SELECT * FROM events").fetchall()
    with store._transaction("approver", owner) as db:
        assert db.execute("SELECT kind FROM events").fetchall() == [{"kind": "approval.requested"}]
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            db.execute("SELECT content FROM memories")
    for role in ("api", "approver", "worker"):
        with (
            store._transaction(role, owner) as db,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            db.execute("UPDATE events SET kind='other' WHERE run_id=%s", (run,))
    with (
        store._transaction("worker", owner) as db,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        db.execute("UPDATE memories SET content='other'")


def test_rejected_event_rolls_back_state_and_cursor(store, owner, monkeypatch):
    session = store.create_session(owner)
    run = store.enqueue(owner, session, "key", "hello", "demo")
    append = store._append
    with monkeypatch.context() as patch:
        # API clients may cancel their runs but cannot record an approval.
        patch.setattr(
            store, "_append", lambda db, r, kind, data: append(db, r, "approval.granted", data)
        )
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            store.cancel(owner, run)
    assert store.get_run(owner, run)["status"] == "queued"
    store.cancel(owner, run)
    assert [(e["seq"], e["kind"]) for e in store.events(owner, run)] == [
        (1, "run.queued"),
        (2, "run.cancelled"),
    ]


def test_memory_compare_and_set(store, owner):
    for path in ("/memories/../note.txt", "/memories/x/y.txt", "/memories/note.txt\n"):
        with pytest.raises(StorageError, match="invalid"):
            store.put_memory(owner, path, "test", 0)
    for content in ('{"api_key": "example"}', "-----BEGIN PRIVATE KEY-----", "x" * 8193):
        with pytest.raises(StorageError, match="invalid"):
            store.put_memory(owner, PATH, content, 0)
    assert store.put_memory(owner, PATH, "original", 0) == 1
    with ThreadPoolExecutor(2) as pool:
        writes = [pool.submit(store.put_memory, owner, PATH, v, 1) for v in ("one", "two")]
    (winner,) = [i for i, job in enumerate(writes) if not job.exception()]
    assert writes[winner].result() == 2
    with pytest.raises(StorageError, match="conflict"):
        writes[1 - winner].result()
    assert store.read_memory(owner, PATH) == {"content": ("one", "two")[winner], "version": 2}
    with store._transaction("api", owner) as db:
        revisions = db.execute("SELECT content FROM memories ORDER BY version").fetchall()
        assert len(revisions) == 2 and revisions[0]["content"] == "original"


def test_queue_races_fencing_and_cancellation(store, owner):
    session = store.create_session(owner)
    with ThreadPoolExecutor(2) as pool:
        jobs = [
            pool.submit(store.enqueue, owner, session, "key", "hello", "demo") for _ in range(2)
        ]
        run = jobs[0].result()
        assert jobs[1].result() == run
        for args in (
            ("key", "hello", "local"),
            ("key", "other", "demo"),
            ("other", "hello", "demo"),
        ):
            with pytest.raises(StorageError, match="conflict"):
                store.enqueue(owner, session, *args)
        claims = list(pool.map(lambda worker: store.claim(worker, 1, "demo"), ("a", "b")))
    (first,) = [job for job in claims if job]
    assert first["id"] == run
    time.sleep(1.05)
    with pytest.raises(StorageError, match="conflict"):
        store.renew(run, first["generation"], 60)
    next_job = store.claim("replacement", 60, "demo")
    assert next_job["generation"] == first["generation"] + 1
    with pytest.raises(StorageError, match="conflict"):
        store.fail(run, first["generation"], "stale")
    store.renew(run, next_job["generation"], 60)
    store.cancel(owner, run)
    with pytest.raises(StorageError, match="conflict"):
        store.finish(run, next_job["generation"], "late", 1)
    assert store.get_run(owner, run)["status"] == "cancelled"
    assert store.enqueue(owner, session, "key", "hello", "demo") == run
    assert not store.claim("other", 60, "demo")


def test_bound_approval_and_receipt_replay(store, owner):
    run, approval = pending_read(store, owner)
    changed = Store(store.dsn, policy="read-v2")
    with pytest.raises(StorageError, match="conflict"):
        store.decide(owner, approval["id"], "wrong", True, by="reader")
    with pytest.raises(StorageError, match="conflict"):
        changed.decide(owner, approval["id"], approval["digest"], True, by="reader")
    store.decide(owner, approval["id"], approval["digest"], True, by="reader")
    with pytest.raises(StorageError, match="conflict"):
        store.decide(owner, approval["id"], approval["digest"], False, by="reader")

    worker = Store(store.dsn)
    job = worker.claim("replacement", 60, "demo")
    assert job["id"] == run and job["approved"] == CALL
    generation = job["generation"]
    with pytest.raises(StorageError, match="conflict"):
        worker.finish(run, generation, "skipped", None)
    for change in (
        {"id": "new"},
        {"path": "/memories/b.txt"},
        {"version": 2},
        {"version": True},
        {"policy": "read-v2"},
        {"extra": None},
    ):
        with pytest.raises(StorageError, match="conflict"):
            worker.execute_read(run, generation, {**CALL, **change})
    with pytest.raises(StorageError, match="conflict"):
        changed.execute_read(run, generation, CALL)

    worker.renew(run, generation, 1)
    original = worker.execute_read(run, generation, CALL)
    assert original == {"version": 1, "content": "private"}
    store.put_memory(owner, PATH, "updated", 1)
    time.sleep(1.05)
    replay = Store(store.dsn)
    retry = replay.claim("resumed", 60, "demo")
    with pytest.raises(StorageError, match="conflict"):
        worker.execute_read(run, generation, CALL)
    assert replay.execute_read(run, retry["generation"], retry["approved"]) == original
    replay.finish(run, retry["generation"], original["content"], None)
    assert store.get_run(owner, run)["result"] == "private"
    events = store.events(owner, run, after=2)
    assert [e["kind"] for e in events] == [
        "approval.requested",
        "approval.granted",
        "run.claimed",
        "tool.completed",
        "run.claimed",
        "run.succeeded",
    ]
    assert events[-1]["data"]["usage"] is None


@pytest.mark.parametrize("approve_first", [False, True])
def test_expiry_before_decision_or_before_read(store, owner, approve_first):
    run, approval = pending_read(store, owner, ttl=1)
    args = (owner, approval["id"], approval["digest"], True)
    if approve_first:
        store.decide(*args, by="reader")
        job = store.claim("late", 60, "demo")
    time.sleep(1.05)
    if approve_first:
        with pytest.raises(StorageError, match="expired"):
            store.execute_read(run, job["generation"], CALL)
        store.fail(run, job["generation"], "expired")
        assert store.get_run(owner, run)["error"] == "expired"
    else:
        with pytest.raises(StorageError, match="expired"):
            store.decide(*args, by="reader")
        assert store.get_run(owner, run)["status"] == "cancelled"
        assert store.events(owner, run)[-1]["kind"] == "approval.expired"
    assert all(event["kind"] != "tool.completed" for event in store.events(owner, run))


@pytest.mark.parametrize("approve_first", [False, True])
def test_target_version_is_checked_again(store, owner, approve_first):
    run, approval = pending_read(store, owner)
    args = (owner, approval["id"], approval["digest"])
    if approve_first:
        store.decide(*args, True, by="reader")
    store.put_memory(owner, PATH, "new", 1)
    if approve_first:
        job = store.claim("second", 60, "demo")
        with pytest.raises(StorageError, match="conflict"):
            store.execute_read(run, job["generation"], CALL)
    else:
        with pytest.raises(StorageError, match="conflict"):
            store.decide(*args, True, by="reader")
        store.decide(*args, False, by="reader")
        assert store.get_run(owner, run)["status"] == "cancelled"
        assert not store.claim("second", 60, "demo")


def test_history_is_bounded_and_separates_modes(store, owner):
    session = store.create_session(owner)
    for index, mode in enumerate(["local", "local", "demo", "local", "local"]):
        run = store.enqueue(owner, session, str(index), f"q{index}", mode)
        worker = store.claim("worker", 60, mode)
        store.finish(run, worker["generation"], f"a{index}", 3)
    assert store.history(owner, session, "local") == [
        {"role": role, "content": prefix + str(index)}
        for index in (1, 3, 4)
        for role, prefix in (("user", "q"), ("assistant", "a"))
    ]
    assert [m["content"] for m in store.history(owner, session, "demo")] == ["q2", "a2"]


def test_mode_is_backfilled_when_the_migration_reruns(store, owner):
    session = store.create_session(owner)
    run = store.enqueue(owner, session, "legacy", "hello", "local")
    with psycopg.connect(store.dsn) as db:
        if db.execute("SHOW is_superuser").fetchone()[0] != "on":
            pytest.skip("Simulating a run queued before the mode column needs a test superuser")
        # A run queued before the column existed has no mode on its row.
        db.execute("SET search_path TO polyagent")
        db.execute("ALTER TABLE runs ALTER COLUMN mode DROP NOT NULL")
        db.execute("UPDATE runs SET mode=NULL WHERE id=%s", (run,))
    store.migrate()
    store.migrate()
    store.check(worker=True)
    assert not store.claim("demo-worker", 60, "demo")
    assert store.claim("local-worker", 60, "local")["id"] == run
    with psycopg.connect(store.dsn) as db, pytest.raises(psycopg.errors.CheckViolation):
        db.execute("UPDATE polyagent.runs SET mode='other' WHERE id=%s", (run,))


def test_owner_without_superuser_migrates_and_fills_mode(store):
    with psycopg.connect(store.dsn) as db:
        if db.execute("SHOW is_superuser").fetchone()[0] != "on":
            pytest.skip("Creating a database and its owner needs a test superuser")
    role = "owner_" + uuid4().hex[:16]
    name = psycopg.sql.Identifier(role)
    login = make_conninfo(store.dsn, dbname=role, user=role)
    with psycopg.connect(store.dsn, autocommit=True) as db:
        db.execute(psycopg.sql.SQL("CREATE ROLE {} LOGIN CREATEROLE").format(name))
        db.execute(psycopg.sql.SQL("CREATE DATABASE {} OWNER {}").format(name, name))
        # The runtime roles are cluster-wide and exist already, as in the Compose stack.
        db.execute(
            psycopg.sql.SQL(
                "GRANT polyagent_api, polyagent_approver, polyagent_worker TO {} "
                "WITH INHERIT FALSE, SET TRUE"
            ).format(name)
        )
    try:
        owner = Store(login)
        owner.migrate()
        with psycopg.connect(login) as db:
            assert db.execute(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
            ).fetchone() == (False, False)
        who = (uuid4().hex, "sam")
        run = owner.enqueue(who, owner.create_session(who), "legacy", "hello", "local")
        with psycopg.connect(login) as db:
            # A pre-mode schema also predates the policy that requires agent mode.
            db.execute("DROP POLICY pending_revision ON polyagent.approvals")
            db.execute("ALTER TABLE polyagent.runs DROP COLUMN mode")
        owner.migrate()
        owner.migrate()
        owner.check(worker=True)
        assert not owner.claim("demo-worker", 60, "demo")
        assert owner.claim("local-worker", 60, "local")["id"] == run
        # The upgrade must restore the policy, including for a waiting demo run.
        _, waiting = pending_read(owner, who)
        with (
            owner._transaction("approver", who) as db,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            db.execute(
                """INSERT INTO approvals(run_id,session_id,tenant_id,user_id,digest,expires_at)
                   SELECT run_id,session_id,tenant_id,user_id,digest,expires_at
                   FROM approvals WHERE id=%s""",
                (waiting["id"],),
            )
        with psycopg.connect(login) as db:
            # Row security binds the owner again after the fill.
            assert db.execute("SELECT count(*) FROM polyagent.runs").fetchone() == (0,)
    finally:
        # Only the database and login this test created.
        with psycopg.connect(store.dsn, autocommit=True) as db:
            db.execute(psycopg.sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(name))
            db.execute(psycopg.sql.SQL("DROP ROLE IF EXISTS {}").format(name))


def test_usage_of_a_failed_run_is_recorded(store, owner):
    session = store.create_session(owner)
    for key, usage in (("counted", 12), ("unknown", None)):
        run = store.enqueue(owner, session, key, "hello", "agent")
        job = store.claim("worker", 60, "agent")
        with pytest.raises(StorageError, match="invalid"):
            store.fail(run, job["generation"], "invalid_arguments", -1)
        store.fail(run, job["generation"], "invalid_arguments", usage)
        assert store.events(owner, run)[-1]["data"] == {
            "error": "invalid_arguments",
            "usage": usage,
        }
        assert store.get_run(owner, run)["error"] == "invalid_arguments"


def test_agent_approval_records_usage_outside_the_digest_and_who_decided(store, owner):
    store.put_memory(owner, PATH, "private", 0)
    session = store.create_session(owner)
    run = store.enqueue(owner, session, "key", "Please read my note", "agent")
    job = store.claim("worker", 60, "agent")
    store.request_approval(run, job["generation"], CALL, 60, usage=40, attempts=2)
    requested = store.events(owner, run)[-1]["data"]
    assert requested["call"] == CALL and (requested["usage"], requested["attempts"]) == (40, 2)
    with store._transaction("api", owner) as db:
        row = db.execute("SELECT * FROM runs WHERE id=%s", (run,)).fetchone()
    assert requested["digest"] == _binding(row, CALL)
    store.decide(owner, requested["id"], requested["digest"], True, by="reader-laptop")
    granted = store.events(owner, run)[-1]
    assert granted["kind"] == "approval.granted" and granted["actor"] == "reader-laptop"
    assert granted["data"] == {
        "id": requested["id"],
        "digest": requested["digest"],
        "by": "reader-laptop",
        "basis": "approve_flag",
    }
    assert store.claim("worker", 60, "agent")["approved"] == CALL


@pytest.mark.parametrize("decision", ["approve", "reject", "expire"])
def test_second_step_keeps_the_first_receipt(store, owner, decision):
    store.put_memory(owner, PATH, "first", 0)
    session = store.create_session(owner)
    run = store.enqueue(owner, session, "key", "Compare", "agent", max_tool_calls=2)
    job = store.claim("proposer", 60, "agent")
    store.request_approval(run, job["generation"], CALL, 60)
    first = store.get_run(owner, run)["approval"]

    def grant():
        store.decide(owner, first["id"], first["digest"], True, by="reader")

    with ThreadPoolExecutor(2) as pool:
        decisions = [pool.submit(grant) for _ in range(2)]
    errors = [job.exception() for job in decisions if job.exception()]
    assert len(errors) == 1 and isinstance(errors[0], StorageError) and str(errors[0]) == "conflict"
    job = store.claim("reader", 60, "agent")
    generation = job["generation"]
    second = {**CALL, "id": "different"}
    with pytest.raises(StorageError, match="conflict"):
        store.request_approval(run, generation, second, 60)
    assert store.execute_read(run, generation, CALL)["content"] == "first"
    with pytest.raises(StorageError, match="conflict"):
        store.request_approval(run, generation, CALL, 60)
    store.request_approval(run, generation, second, 1 if decision == "expire" else 60)
    waiting = store.get_run(owner, run)["approval"]
    assert waiting["step"] == 2 and waiting["digest"] != first["digest"]
    for bad_id, bad_digest in (
        (first["id"], waiting["digest"]),
        (waiting["id"], first["digest"]),
    ):
        with pytest.raises(StorageError, match="conflict"):
            store.decide(owner, bad_id, bad_digest, True, by="reader")
    args = (owner, waiting["id"], waiting["digest"])
    if decision == "expire":
        time.sleep(1.05)
        with pytest.raises(StorageError, match="expired"):
            store.decide(*args, True, by="reader")
    else:
        store.decide(*args, decision == "approve", by="reader")
    if decision == "approve":
        job = store.claim("replacement", 60, "agent")
        assert job["previous"] == [(CALL, "first")]
        generation = job["generation"]
        with pytest.raises(StorageError, match="conflict"):
            store.finish(run, generation, "missing second receipt", 0)
        with pytest.raises(StorageError, match="conflict"):
            store.execute_read(run, generation, CALL)
        assert store.execute_read(run, generation, second) == store.execute_read(
            run, generation, second
        )
        with pytest.raises(StorageError, match="conflict"):
            store.request_approval(run, generation, {**CALL, "id": "third"}, 60)
        store.finish(run, generation, "done", 0)
    events = store.events(owner, run)
    receipts = [e["data"] for e in events if e["kind"] == "tool.completed"]
    assert receipts[0]["result"]["content"] == "first"
    assert receipts[0]["approval_id"] == first["id"]
    if decision == "approve":
        assert [r["call_id"] for r in receipts] == ["call", "different"]
        assert receipts[1]["approval_id"] == waiting["id"]
    else:
        assert len(receipts) == 1
        assert store.get_run(owner, run)["status"] == "cancelled"
        assert events[-1]["kind"] == (
            "approval.expired" if decision == "expire" else "approval.rejected"
        )
        assert events[-1]["actor"] == "reader"
        assert events[-1]["data"]["basis"] == (
            "deadline" if decision == "expire" else "approve_flag"
        )


def test_required_read_cannot_use_an_older_receipt_or_a_different_version(store, owner):
    old_run, approval = pending_read(store, owner)
    store.decide(owner, approval["id"], approval["digest"], True, "reader")
    job = store.claim("first", 60, "demo")
    store.execute_read(old_run, job["generation"], CALL)
    store.finish(old_run, job["generation"], "private", None)
    session = job["session_id"]
    store.put_memory(owner, PATH, "replacement", 1)
    target = {"path": PATH, "version": 1}
    run = store.enqueue(owner, session, "again", "answer", "agent", required_reads=[target])
    assert store.get_run(owner, run)["reads"]["missing"] == [target]
    proposer = store.claim("proposer", 60, "agent")
    call = {**CALL, "version": 2}
    store.request_approval(run, proposer["generation"], call, 60)
    request = store.get_run(owner, run)["approval"]
    store.decide(owner, request["id"], request["digest"], True, "reader")
    job = store.claim("reader", 60, "agent")
    store.execute_read(run, job["generation"], call)
    store.finish(run, job["generation"], "private", 20)
    result = store.get_run(owner, run)
    assert result["error"] == "required_read_missing"
    assert result["reads"]["missing"] == [target]
    assert result["reads"]["completed"][0]["version"] == 2


def test_expiry_races_decision_and_two_workers(store, owner):
    run, approval = pending_read(store, owner, ttl=1)
    assert not store.expire_one("timer", "demo")
    assert store.get_run(owner, run)["status"] == "awaiting_approval"
    time.sleep(1.05)
    assert not store.expire_one("other", "agent")

    def decide():
        with pytest.raises(StorageError, match="expired|conflict"):
            store.decide(owner, approval["id"], approval["digest"], True, by="reader")

    with ThreadPoolExecutor(3) as pool:
        contenders = [pool.submit(store.expire_one, w, "demo") for w in ("timer1", "timer2")]
        submitted = pool.submit(decide)
    submitted.result()
    assert sum(c.result() for c in contenders) <= 1
    assert store.get_run(owner, run)["status"] == "cancelled"
    assert not store.expire_one("late", "demo")
    chain = store.events(owner, run)
    assert [e["kind"] for e in chain[2:]] == ["approval.requested", "approval.expired"]
    assert chain[-1]["data"]["id"] == approval["id"]
    assert chain[-1]["data"]["digest"] == approval["digest"]
    assert store.enqueue(owner, chain[0]["session_id"], "next", "hello", "demo")


def _wait_run_locked(dsn, owner, run_id, timeout=2.0):
    deadline = time.monotonic() + timeout
    with psycopg.connect(dsn) as probe:
        while time.monotonic() < deadline:
            try:
                probe.execute("SET LOCAL ROLE polyagent_api")
                probe.execute("SET LOCAL search_path TO pg_catalog, polyagent, pg_temp")
                probe.execute(
                    "SELECT set_config('app.tenant_id', %s, true), "
                    "set_config('app.user_id', %s, true)",
                    owner,
                )
                probe.execute("SELECT id FROM runs WHERE id=%s FOR UPDATE NOWAIT", (run_id,))
            except psycopg.errors.LockNotAvailable:
                probe.rollback()
                return
            probe.rollback()
            time.sleep(0.01)
    raise AssertionError("decision did not acquire the run lock before timeout")


@pytest.mark.parametrize("case", ["approve", "reject", "background"])
def test_decision_blocked_on_session_lock_past_expiry_cannot_commit(store, owner, case):
    if case == "background":
        target = Store(store.dsn, workspace_image="sha256:" + "b" * 64)
        session = target.create_session(owner)
        target.put_workspace(owner, session, {"test.py": "print(1)"}, 0)
        run = target.enqueue(owner, session, "key", "run", "agent", workspace=True)
        gen = target.claim("first", 60, "agent")["generation"]
        call = {
            "id": "call",
            "policy": "offline-kvm-v1",
            "name": "run_command",
            "args": {"argv": ["python", "test.py"]},
        }
        target.request_approval(run, gen, call, 2)
        approval = target.get_run(owner, run)["approval"]
        mode, approve, background = "agent", True, True
    else:
        target = store
        run, approval = pending_read(store, owner, ttl=2)
        session = store.events(owner, run)[0]["session_id"]
        mode, approve, background = "demo", case == "approve", False

    with ThreadPoolExecutor(max_workers=2) as pool:
        with target._transaction("api", owner) as blocker:
            blocker.execute("SELECT id FROM sessions WHERE id=%s FOR SHARE", (session,))
            first = pool.submit(
                target.decide,
                owner,
                approval["id"],
                approval["digest"],
                approve,
                by="reviewer-a",
                background=background,
            )
            _wait_run_locked(target.dsn, owner, run)
            remaining = blocker.execute(
                "SELECT extract(epoch FROM expires_at - clock_timestamp()) AS s "
                "FROM approvals WHERE id=%s",
                (approval["id"],),
            ).fetchone()["s"]
            assert remaining > 0
            second = pool.submit(
                target.decide,
                owner,
                approval["id"],
                approval["digest"],
                not approve,
                by="reviewer-b",
            )
            time.sleep(float(remaining) + 0.15)
            assert blocker.execute(
                "SELECT clock_timestamp() >= expires_at AS done FROM approvals WHERE id=%s",
                (approval["id"],),
            ).fetchone()["done"]
        with pytest.raises(StorageError, match="expired"):
            first.result(timeout=10)
        with pytest.raises(StorageError, match="conflict"):
            second.result(timeout=10)

    state = target.get_run(owner, run)
    assert state["status"] == "cancelled" and state["background_approval"] is None
    chain = target.events(owner, run)
    assert [e["kind"] for e in chain[2:]] == ["approval.requested", "approval.expired"]
    assert chain[-1]["actor"] == "reviewer-a"
    assert chain[-1]["data"] == {
        "id": approval["id"],
        "digest": approval["digest"],
        "by": "reviewer-a",
        "basis": "deadline",
    }
    assert not target.claim("late", 60, mode)
    if background:
        assert not target.claim("late-bg", 60, mode, background=True)
    assert target.enqueue(owner, session, "next", "hello", mode)


def test_decision_blocked_on_session_lock_past_time_limit_fails_run(store, owner):
    store.put_memory(owner, PATH, "private", 0)
    session = store.create_session(owner)
    run = store.enqueue(owner, session, "key", "read", "demo", limits=Limits(seconds=2))
    job = store.claim("first", 60, "demo")
    store.request_approval(run, job["generation"], CALL, 60)
    approval = store.get_run(owner, run)["approval"]

    with ThreadPoolExecutor(max_workers=1) as pool:
        with store._transaction("api", owner) as blocker:
            blocker.execute("SELECT id FROM sessions WHERE id=%s FOR SHARE", (session,))
            first = pool.submit(
                store.decide, owner, approval["id"], approval["digest"], True, by="reviewer-a"
            )
            _wait_run_locked(store.dsn, owner, run)
            remaining = blocker.execute(
                "SELECT extract(epoch FROM deadline - clock_timestamp()) AS s FROM runs WHERE id=%s",
                (run,),
            ).fetchone()["s"]
            assert remaining > 0
            time.sleep(float(remaining) + 0.15)
            assert blocker.execute(
                "SELECT clock_timestamp() >= deadline AS done FROM runs WHERE id=%s",
                (run,),
            ).fetchone()["done"]
        with pytest.raises(StorageError, match="time_limit"):
            first.result(timeout=10)

    state = store.get_run(owner, run)
    assert state["status"] == "failed" and state["error"] == "time_limit"
    chain = store.events(owner, run)
    assert [e["kind"] for e in chain[-2:]] == ["limit.exceeded", "run.failed"]
    assert [e["actor"] for e in chain[-2:]] == [owner[1], owner[1]]
    assert "approval.granted" not in [e["kind"] for e in chain]
    assert not store.claim("late", 60, "demo")


def test_timer_never_revokes_an_accepted_grant(store, owner):
    run, approval = pending_read(store, owner, ttl=1)
    store.decide(owner, approval["id"], approval["digest"], True, by="reader")
    time.sleep(1.05)
    assert not store.expire_one("timer", "demo")
    assert store.get_run(owner, run)["status"] == "queued"
    job = store.claim("reader", 60, "demo")
    with pytest.raises(StorageError, match="expired"):
        store.execute_read(run, job["generation"], CALL)
    assert store.events(owner, run)[-1]["kind"] == "run.claimed"


def test_worker_cannot_forge_an_early_expiry_or_a_grant(store, owner):
    run, approval = pending_read(store, owner)
    data = {"id": approval["id"], "digest": approval["digest"]}
    for kind in ("approval.granted", "approval.expired"):
        with (
            store._transaction("worker", owner) as db,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            row = db.execute("SELECT * FROM runs WHERE id=%s", (run,)).fetchone()
            store._append(db, row, kind, data)
    with (
        store._transaction("worker", owner) as db,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        db.execute("UPDATE runs SET status='cancelled' WHERE id=%s", (run,))
    assert store.get_run(owner, run)["status"] == "awaiting_approval"


def test_outstanding_model_reservation_survives_reclaim_and_settles_once(store, owner):
    session = store.create_session(owner)
    run = store.enqueue(owner, session, "k", "q", "local", limits=Limits(tokens=8192))
    first = store.claim("first", 1, "local")
    ordinal = store.reserve(run, first["generation"])
    store.dispatch(run, first["generation"], ordinal)
    with pytest.raises(StorageError, match="conflict"):
        store.dispatch(run, first["generation"], ordinal)
    time.sleep(1.05)
    replacement = store.claim("second", 60, "local")
    assert replacement["id"] == run
    with pytest.raises(StorageError, match="token_limit"):
        store.reserve(run, replacement["generation"])
    state = store.get_run(owner, run)
    assert state["model_usage"]["pending"] == 1 and state["model_usage"]["reserved_tokens"] == 8192
    with pytest.raises(StorageError, match="conflict"):
        store.settle(run, replacement["generation"], ordinal, 1)
    assert state["status"] == "failed" and state["error"] == "token_limit"
    store.settle(run, first["generation"], ordinal, 20)
    with pytest.raises(StorageError, match="conflict"):
        store.settle(run, first["generation"], ordinal, 500)
    state = store.get_run(owner, run)
    assert state["model_usage"] == {
        "requests": 1,
        "reported_tokens": 20,
        "reserved_tokens": 0,
        "pending": 0,
        "unreported": 0,
    }
    assert state["status"] == "failed"
    with store._transaction("api", (owner[0], "other")) as db:
        assert db.execute("SELECT * FROM model_attempts WHERE run_id=%s", (run,)).fetchall() == []
    with (
        store._transaction("approver", owner) as db,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        db.execute("SELECT * FROM model_attempts")


@pytest.mark.parametrize("late_decision", [True, False])
def test_time_limit_also_covers_approval_wait(store, owner, late_decision):
    store.put_memory(owner, PATH, "private", 0)
    run = store.enqueue(
        owner, store.create_session(owner), "k", "q", "agent", limits=Limits(seconds=1)
    )
    job = store.claim("first", 60, "agent")
    store.request_approval(run, job["generation"], CALL, 60)
    waiting = store.get_run(owner, run)
    approval = waiting["approval"]
    time.sleep(1.05)
    if late_decision:
        with pytest.raises(StorageError, match="time_limit"):
            store.decide(owner, approval["id"], approval["digest"], True, "user")
    else:
        assert store.expire_one("timer", "agent")
    assert not store.expire_one("other", "agent")
    state = store.get_run(owner, run)
    assert state["error"] == "time_limit" and state["deadline"] == waiting["deadline"]
    assert [e["kind"] for e in store.events(owner, run)[-2:]] == ["limit.exceeded", "run.failed"]


@pytest.mark.parametrize("dispatched", [True, False])
def test_cancellation_between_reservation_and_settlement(store, owner, dispatched):
    session = store.create_session(owner)
    run = store.enqueue(owner, session, "k", "q", "local")
    generation = store.claim("first", 60, "local")["generation"]
    ordinal = store.reserve(run, generation)
    if dispatched:
        store.dispatch(run, generation, ordinal)
    store.cancel(owner, run)
    with pytest.raises(StorageError, match="conflict"):
        store.dispatch(run, generation, ordinal)
    if dispatched:
        store.settle(run, generation, ordinal, 10)
    else:
        with pytest.raises(StorageError, match="conflict"):
            store.settle(run, generation, ordinal, 10)
    state = store.get_run(owner, run)
    assert state["status"] == "cancelled"
    assert state["model_usage"]["reported_tokens"] == (10 if dispatched else None)
    assert store.events(owner, run)[-1]["kind"] == "run.cancelled"


def test_approver_cannot_fail_an_earlier_success_or_skip_the_limit_record(store, owner):
    store.put_memory(owner, PATH, "private", 0)
    for granted in [True, False]:
        run = store.enqueue(
            owner, store.create_session(owner), "key", "q", "agent", limits=Limits(seconds=2)
        )
        job = store.claim("proposer", 60, "agent")
        store.request_approval(run, job["generation"], CALL, 60)
        approval = store.get_run(owner, run)["approval"]
        if granted:
            store.decide(owner, approval["id"], approval["digest"], True, "reader")
            job = store.claim("reader", 60, "agent")
            store.execute_read(run, job["generation"], CALL)
            store.finish(run, job["generation"], "ok", None)
            completed = run
    time.sleep(2.1)
    with store._transaction("approver", owner) as db:
        assert db.execute("UPDATE runs SET status='failed' WHERE id=%s", (completed,)).rowcount == 0
    assert store.get_run(owner, completed)["status"] == "succeeded"
    with (
        store._transaction("approver", owner) as db,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        db.execute("UPDATE runs SET status='failed' WHERE id=%s", (run,))
    assert store.get_run(owner, run)["status"] == "awaiting_approval"


@pytest.mark.parametrize("kind", ["limit.exceeded", "run.failed"])
def test_time_limit_cannot_commit_an_isolated_event(store, owner, kind):
    store.put_memory(owner, PATH, "private", 0)
    run = store.enqueue(
        owner, store.create_session(owner), "k", "q", "agent", limits=Limits(seconds=1)
    )
    job = store.claim("worker", 60, "agent")
    store.request_approval(run, job["generation"], CALL, 60)
    time.sleep(1.05)
    data = {"error": "time_limit"}
    if kind == "run.failed":
        data["usage"] = None
    with pytest.raises(psycopg.errors.CheckViolation), store._transaction("approver", owner) as db:
        row = db.execute("SELECT * FROM runs WHERE id=%s", (run,)).fetchone()
        store._append(db, row, kind, data)
    assert store.get_run(owner, run)["error"] is None
    assert store.events(owner, run)[-1]["kind"] == "approval.requested"
    assert store.expire_one("timer", "agent")
    assert store.get_run(owner, run)["error"] == "time_limit"


@pytest.mark.parametrize("late_tokens", [8192, 8195])
def test_late_usage_cannot_leave_an_unaffordable_approval(store, owner, late_tokens):
    store.put_memory(owner, PATH, "private", 0)
    run = store.enqueue(
        owner, store.create_session(owner), "task", "q", "agent", limits=Limits(tokens=16419)
    )
    old = store.claim("old", 1, "agent")["generation"]
    previous = store.reserve(run, old)
    store.dispatch(run, old, previous)
    time.sleep(1.05)
    current = store.claim("replacement", 60, "agent")["generation"]
    new = store.reserve(run, current)
    store.dispatch(run, current, new)
    store.settle(run, current, new, 35)
    store.request_approval(run, current, CALL, 60, attempts=1, usage=35)
    pending = store.get_run(owner, run)["approval"]
    store.settle(run, old, previous, late_tokens)
    args = (owner, pending["id"], pending["digest"], True, "reader")
    if late_tokens == 8192:
        store.decide(*args)
        assert store.get_run(owner, run)["status"] == "queued"
    else:
        with pytest.raises(StorageError, match="conflict"):
            store.decide(*args)
        state = store.get_run(owner, run)
        assert state["status"] == "failed" and state["error"] == "token_limit"
        events = [e["kind"] for e in store.events(owner, run)]
        assert events[-2:] == ["limit.exceeded", "run.failed"]
        assert "approval.granted" not in events


@pytest.mark.parametrize("view", ["events", "get_run"])
def test_observer_does_not_hide_ready_run_from_worker(store, owner, monkeypatch, view):
    sid = store.create_session(owner)
    run = store.enqueue(owner, sid, "observe", "test", "agent")
    reader = Store(store.dsn)

    @contextmanager
    def concurrent(*args, **kwargs):
        with store._transaction(*args, **kwargs) as db:
            yield db
            # Keep the actual reader transaction open while another connection
            # claims the run and commits a result.
            job = store.claim("concurrent", 60, "agent")
            assert job and job["id"] == run
            store.finish(run, job["generation"], "answer", 0)
            row = db.execute("SELECT status FROM runs WHERE id=%s", (run,)).fetchone()
            assert row["status"] == "queued"

    monkeypatch.setattr(reader, "_transaction", concurrent)
    snapshot = getattr(reader, view)(owner, run)
    if view == "events":
        assert [r["kind"] for r in snapshot] == ["run.queued"]
        assert store.events(owner, run, snapshot[0]["seq"])[-1]["kind"] == "run.succeeded"
    else:
        assert snapshot["status"] == "queued" and snapshot["result"] is None
        assert store.get_run(owner, run)["result"] == "answer"
    with pytest.raises(StorageError, match="not_found"):
        getattr(store, view)((owner[0], "other"), run)


@pytest.mark.parametrize("outcome", ["run.failed", "approval.expired", "approval.rejected"])
def test_final_receipt_dispositions_and_database_scope(store, owner, outcome):
    store.put_memory(owner, PATH, "test", 0)
    session = store.create_session(owner)
    run = store.enqueue(owner, session, "key", "test", "demo", recipient="desktop")
    job = store.claim("worker", 60, "demo")
    if outcome == "run.failed":
        store.fail(run, job["generation"], "failure")
    else:
        expired = outcome == "approval.expired"
        store.request_approval(run, job["generation"], CALL, 1 if expired else 60)
        if expired:
            time.sleep(1.1)
            assert store.expire_one("timer", "demo")
        else:
            vote = store.get_run(owner, run)["approval"]
            store.decide(owner, vote["id"], vote["digest"], False, "reviewer")
    rows = store.events(owner, run)
    assert rows[-1]["kind"] == outcome
    assert store.pending_delivery(owner, "desktop")["items"][0]["id"] == run
    for recipient, event in (("wrong", rows[-1]), ("desktop", rows[0])):
        with (
            pytest.raises(psycopg.errors.InsufficientPrivilege),
            store._transaction("api", owner) as db,
        ):
            db.execute(
                "INSERT INTO delivery_receipts(run_id,session_id,tenant_id,user_id,recipient,event_id)"
                " VALUES (%s,%s,%s,%s,%s,%s)",
                (run, session, *owner, recipient, event["id"]),
            )
    store.acknowledge(owner, run, "desktop", rows[-1]["id"])
    assert not store.pending_delivery(owner, "desktop")["items"]
    with store._transaction("api", (owner[0], "other")) as db:
        assert not db.execute("SELECT 1 FROM delivery_receipts WHERE run_id=%s", (run,)).fetchone()
    with (
        pytest.raises(psycopg.errors.InsufficientPrivilege),
        store._transaction("api", owner) as db,
    ):
        db.execute("UPDATE delivery_receipts SET recipient='other' WHERE run_id=%s", (run,))


def test_replaying_a_legacy_run_does_not_redirect_it(store, owner):
    session = store.create_session(owner)
    run = store.enqueue(owner, session, "legacy", "example", "demo")
    store.cancel(owner, run)
    event = store.events(owner, run)[-1]
    assert store.enqueue(owner, session, "legacy", "example", "demo", recipient="cli") == run
    assert store.get_run(owner, run)["delivery"] is None
    assert not store.pending_delivery(owner, "cli")["items"]
    with pytest.raises(StorageError, match="recipient_mismatch"):
        store.acknowledge(owner, run, "cli", event["id"])


def test_paused_review_keeps_original_decision_and_deadline(store, owner):
    run, approval = pending_read(store, owner)
    tag = uuid4().hex
    a = (owner, run, tag, "app")
    assert store.pause(*a) == store.pause(*a) == "paused"
    state = store.get_run(owner, run)
    assert state["approval"] == approval and state["status"] == "paused"
    assert state["pause"]["checkpoint"]["return_to"] == "awaiting_approval"
    with pytest.raises(StorageError, match="conflict"):
        store.decide(owner, approval["id"], approval["digest"], True, "reviewer")
    with pytest.raises(StorageError, match="not_found"):
        store.resume((owner[0], "other"), run, tag, "app")
    with pytest.raises(StorageError, match="conflict"):
        store.resume(owner, run, uuid4().hex, "app")
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(store.resume, *a)
        second = pool.submit(store.resume, *a)
        first.result()
        second.result()
    assert store.get_run(owner, run)["deadline"] == state["deadline"]
    assert store.get_run(owner, run)["approval"] == approval
    store.decide(owner, approval["id"], approval["digest"], True, "reviewer")
    job = store.claim("replacement", 60, "demo")
    assert job["approved"] == CALL
    assert store.execute_read(run, job["generation"], CALL)["content"] == "private"
    store.finish(run, job["generation"], "private", None)
    events = [e["kind"] for e in store.events(owner, run)]
    assert (
        events.count("pause.requested")
        == events.count("run.paused")
        == events.count("run.resumed")
        == 1
    )
    assert events.count("approval.granted") == 1 and events.count("tool.completed") == 1


def test_paused_review_still_expires(store, owner):
    run, _ = pending_read(store, owner, 1)
    tag = uuid4().hex
    store.pause(owner, run, tag, "app")
    time.sleep(1.1)
    assert store.expire_one("timer", "demo")
    state = store.get_run(owner, run)
    assert state["status"] == "cancelled" and state["pause"] is None
    with pytest.raises(StorageError, match="conflict"):
        store.resume(owner, run, tag, "app")


def test_paused_queue_not_claimed_and_cancel_wins(store, owner):
    run = store.enqueue(owner, store.create_session(owner), "pause", "test", "demo")
    tag = uuid4().hex
    store.pause(owner, run, tag, "first")
    assert store.claim("early", 60, "demo") is None
    with ThreadPoolExecutor(max_workers=2) as pool:
        cancel = pool.submit(store.cancel, owner, run)
        restart = pool.submit(store.resume, owner, run, tag, "second")
        cancel.result()
        try:
            restart.result()
        except StorageError as e:
            assert str(e) == "conflict"
    assert store.claim("late", 60, "demo") is None
    assert store.get_run(owner, run)["status"] == "cancelled"
    events = [e["kind"] for e in store.events(owner, run)]
    assert events[-1] == "run.cancelled" and events.count("run.resumed") <= 1


def test_paused_after_claim_counts_wall_time_and_fences_late_worker(store, owner):
    from polyagent_runtime.storage import RunPaused

    run = store.enqueue(
        owner, store.create_session(owner), "pause", "test", "demo", limits=Limits(seconds=1)
    )
    job = store.claim("worker", 60, "demo")
    tag = uuid4().hex
    assert store.pause(owner, run, tag, "first") == "pausing"
    with pytest.raises(RunPaused):
        store.renew(run, job["generation"], 120)
    assert store.get_run(owner, run)["status"] == "paused"
    with pytest.raises(StorageError, match="conflict"):
        store.finish(run, job["generation"], "old", 0)
    time.sleep(1.1)
    with pytest.raises(StorageError, match="time_limit"):
        store.resume(owner, run, tag, "first")
    assert store.expire_one("timer", "demo")
    assert store.get_run(owner, run)["error"] == "time_limit"


def test_pause_before_model_dispatch_preserves_the_reservation(store, owner):
    from polyagent_runtime.storage import RunPaused

    run = store.enqueue(
        owner,
        store.create_session(owner),
        "reserve",
        "test",
        "agent",
        limits=Limits(requests=2, tokens=16384),
    )
    job = store.claim("first", 60, "agent")
    ordinal = store.reserve(run, job["generation"])
    tag = uuid4().hex
    store.pause(owner, run, tag, "owner")
    with pytest.raises(RunPaused):
        store.dispatch(run, job["generation"], ordinal)
    state = store.get_run(owner, run)
    assert state["pause"]["checkpoint"]["remaining"] == {
        "requests": 1,
        "tokens": 8192,
        "tool_calls": 1,
    }
    store.resume(owner, run, tag, "owner")
    assert store.claim("second", 60, "agent")["id"] == run
    with pytest.raises(StorageError, match="conflict"):
        store.dispatch(run, job["generation"], ordinal)
    with store._transaction("api", owner) as db:
        assert (
            db.execute("SELECT dispatch_at FROM model_attempts WHERE run_id=%s", (run,)).fetchone()[
                "dispatch_at"
            ]
            is None
        )


def review_request(store, owner, ttl=60):
    store.put_memory(owner, PATH, "first", 0)
    store.put_memory(owner, "/memories/second.txt", "second", 0)
    run = store.enqueue(owner, store.create_session(owner), "test", "read", "agent")
    job = store.claim("agent", 60, "agent")
    assert job["id"] == run
    store.request_approval(run, job["generation"], CALL, ttl)
    return run, store.get_run(owner, run)["approval"]


def test_corrected_read_cannot_be_decided_using_an_earlier_proposal(store, owner):
    run, a = review_request(store, owner)
    args = {"path": "/memories/second.txt", "version": 1}
    for bad in ({**args, "version": True}, {**args, "path": "/else.txt"}, {**args, "extra": 1}):
        with pytest.raises(StorageError):
            store.revise(owner, a["id"], a["digest"], bad, "first")
    b = store.revise(owner, a["id"], a["digest"], args, "first")
    c = store.revise(owner, b["id"], b["digest"], {**args, "path": PATH}, "second")
    assert a["expires_at"] == b["expires_at"] == c["expires_at"]
    assert a["step"] == b["step"] == c["step"] == 1
    assert a["digest"] != c["digest"]
    assert store.revise(owner, a["id"], a["digest"], args, "first") == b
    for stale in (a, b):
        with pytest.raises(StorageError, match="conflict"):
            store.decide(owner, stale["id"], stale["digest"], True, "reader")
    # Simulate an obsolete client that only understands the first request.
    with (
        pytest.raises(psycopg.errors.UniqueViolation),
        store._transaction("approver", owner) as conn,
    ):
        row = conn.execute("SELECT * FROM runs WHERE id=%s", (run,)).fetchone()
        store._append(conn, row, "approval.granted", {"id": a["id"], "digest": a["digest"]})
    store.decide(owner, c["id"], c["digest"], True, "review")
    job = store.claim("next", 60, "agent")
    assert job["approved"] == c["call"]
    with pytest.raises(StorageError, match="conflict"):
        store.execute_read(run, job["generation"], a["call"])
    assert store.execute_read(run, job["generation"], c["call"])["content"] == "first"
    store.finish(run, job["generation"], "read", 0)
    completed = store.get_run(owner, run)["reads"]["completed"]
    assert len(completed) == 1 and completed[0]["approval_id"] == c["id"]


def test_revised_read_retains_expiry_and_document_version(store, owner):
    run, a = review_request(store, owner, ttl=2)
    args = {"path": "/memories/second.txt", "version": 1}
    b = store.revise(owner, a["id"], a["digest"], args, "editor")
    store.put_memory(owner, args["path"], "rotated", 1)
    with pytest.raises(StorageError, match="conflict"):
        store.decide(owner, b["id"], b["digest"], True, "reader")
    with pytest.raises(StorageError, match="conflict"):
        store.revise(owner, b["id"], b["digest"], {**args, "version": 2}, "editor")
    time.sleep(2.05)
    with pytest.raises(StorageError, match="expired"):
        store.revise(owner, b["id"], b["digest"], {**args, "path": PATH}, "editor")
    assert store.expire_one("timer", "agent")
    events = store.events(owner, run)
    assert events[-1]["kind"] == "approval.expired" and events[-1]["data"]["id"] == b["id"]
    assert store.get_run(owner, run)["status"] == "cancelled"


@pytest.mark.parametrize("winner", ["editor", "reviewer"])
def test_decision_races_revision_under_the_run_lock(store, owner, winner, monkeypatch):
    from threading import Event

    run, a = review_request(store, owner)
    locked, started, release = Event(), Event(), Event()
    append = store._append

    def hold(db, row, kind, data):
        if not locked.is_set() and kind in ("approval.revised", "approval.granted"):
            locked.set()
            assert release.wait(10)
        append(db, row, kind, data)

    monkeypatch.setattr(store, "_append", hold)

    def submit(by):
        if by != winner:
            started.set()
        if by == "reviewer":
            return store.decide(owner, a["id"], a["digest"], True, by)
        return store.revise(
            owner, a["id"], a["digest"], {"path": "/memories/second.txt", "version": 1}, by
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(submit, winner)
        assert locked.wait(10)
        second = pool.submit(submit, "reviewer" if winner == "editor" else "editor")
        assert started.wait(10)
        release.set()
        revised = first.result(timeout=10)
        with pytest.raises(StorageError, match="conflict"):
            second.result(timeout=10)
    if revised:
        assert not store.claim("premature", 60, "agent")
        store.decide(owner, revised["id"], revised["digest"], True, "reviewer")
    job = store.claim("executor", 60, "agent")
    actual = store.execute_read(run, job["generation"], job["approved"])
    assert actual["content"] == ("second" if winner == "editor" else "first")
    assert sum(e["kind"] == "tool.completed" for e in store.events(owner, run)) == 1


def _confirm(store, owner, plan, criterion):
    draft = store.get_run(owner, plan)["draft"]
    revision = PlanRevision(
        base=draft["digest"],
        requirements={"read": "Read the source"},
        tasks=[
            {
                **t,
                "goal": "inspect",
                "success": criterion,
                "covers": ["read"],
                "adopt": ["success"] if criterion == "Verify" else [],
            }
            for t in draft["tasks"]
        ],
    )
    return store.confirm_plan(owner, plan, revision, "op")["digest"]


def _draft(store, owner, sid, key="draft", workspace=False, criterion="Check note"):
    plan = store.enqueue(owner, sid, key, "propose", "agent", planning=True, workspace=workspace)
    g = store.claim("planner", 60, "agent")["generation"]
    tasks = [
        {"id": "first", "goal": "Read", "success": "Source found", "after": []},
        {"id": "last", "goal": "Verify", "success": "Check the result", "after": ["first"]},
    ]
    store.finish(plan, g, json.dumps({"tasks": tasks}), 8)
    return {"plan_id": plan, "digest": _confirm(store, owner, plan, criterion)}


@pytest.mark.parametrize("outcome", ["accepted", "rejected", "cancelled", "failed"])
def test_task_requires_proof_and_operator_decision(store, owner, outcome):
    sid = store.create_session(owner)
    store.put_memory(owner, PATH, "value", 0)
    store.put_memory(owner, "/memories/unlisted.txt", "other", 0)
    link = _draft(store, owner, sid)
    plan = link["plan_id"]

    def submit(label="first", key="start", binding=link):
        return store.enqueue(
            owner,
            sid,
            key,
            "inspect",
            "agent",
            recipient="author",
            task=Assignment(**binding, id=label, criterion="Check note"),
            required_reads=[{"path": PATH, "version": 1}],
        )

    def status():
        return store.tasks(owner, plan)["tasks"]

    assert status()["first"]["status"] == "ready"
    with pytest.raises(StorageError, match="not_found"):
        store.tasks((owner[0], "another"), plan)
    with pytest.raises(StorageError, match="conflict"):
        submit(binding={**link, "digest": "0" * 64})
    with pytest.raises(StorageError, match="conflict"):
        submit("last")
    run = submit()
    assert run == submit()
    assert status()["first"]["assignee"] == "author"
    g = store.claim("a", 60, "agent")["generation"]
    with pytest.raises(StorageError, match="outside_task"):
        store.request_approval(run, g, {**CALL, "path": "/memories/unlisted.txt"}, 60)
    if outcome == "failed":
        store.finish(run, g, "done", 3)
        assert status()["first"]["error"] == "required_read_missing"
    elif outcome == "cancelled":
        store.cancel(owner, run)
    else:
        store.request_approval(run, g, CALL, 60)
        a = store.get_run(owner, run)["approval"]
        with pytest.raises(StorageError, match="outside_task"):
            store.revise(
                owner,
                a["id"],
                a["digest"],
                {"path": "/memories/unlisted.txt", "version": 1},
                "editor",
            )
        store.decide(owner, a["id"], a["digest"], True, "reviewer")
        job = store.claim("b", 60, "agent")
        store.execute_read(run, job["generation"], CALL)
        store.finish(run, job["generation"], "value", 5)
        first = status()["first"]
        assert first["status"] == "awaiting_review"
        with pytest.raises(StorageError, match="conflict"):
            submit("last", "next")
        with pytest.raises(StorageError, match="conflict"):
            store.review_task(owner, run, "0" * 64, True, "reviewer")
        approve = outcome == "accepted"
        for _ in range(2):
            store.review_task(owner, run, first["result_digest"], approve, "reviewer")
        with pytest.raises(StorageError, match="conflict"):
            store.review_task(owner, run, first["result_digest"], not approve, "reviewer")
        assert sum(e["kind"] == "task.reviewed" for e in store.events(owner, run)) == 1
    assert status()["first"]["status"] == outcome
    with pytest.raises(StorageError, match="conflict"):
        submit(key="duplicate")
    if outcome == "accepted":
        assert status()["last"]["status"] == "ready"
        next_run = submit("last", "next")
        assert next_run != run
        store.cancel(owner, next_run)
    else:
        assert status()["last"]["waiting_for"] == ["first"]
        with pytest.raises(StorageError, match="conflict"):
            submit("last", "next")
    new = _draft(store, owner, sid, "new")
    assert store.tasks(owner, plan)["inactive"] == "superseded"
    assert store.tasks(owner, new["plan_id"])["tasks"]["last"]["status"] == "blocked"
    assert submit() == run


def test_task_rejects_changed_workspace_and_an_earlier_review(store, owner):
    fixed = Store(store.dsn, workspace_image="sha256:" + "a" * 64)
    sid = fixed.create_session(owner)
    fixed.put_workspace(owner, sid, {"tests.py": "print(1)"}, 0)
    fixed.put_memory(owner, PATH, "value", 0)
    link = _draft(fixed, owner, sid, workspace=True, criterion="Review result")

    def submit(label, key):
        return fixed.enqueue(
            owner,
            sid,
            key,
            "inspect",
            "agent",
            workspace=True,
            recipient="op",
            task=Assignment(**link, id=label, criterion="Review result"),
            required_reads=[{"path": PATH, "version": 1}],
        )

    rid = submit("first", "k")
    g = fixed.claim("a", 60, "agent")["generation"]
    fixed.request_approval(rid, g, CALL, 60)
    a = fixed.get_run(owner, rid)["approval"]
    fixed.decide(owner, a["id"], a["digest"], True, "op")
    g = fixed.claim("b", 60, "agent")["generation"]
    fixed.execute_read(rid, g, CALL)
    fixed.finish(rid, g, "value", 3)
    board = fixed.tasks(owner, link["plan_id"])
    digest = board["tasks"]["first"]["result_digest"]
    fixed.put_workspace(owner, sid, {"tests.py": "print(2)"}, 1)
    fixed.put_workspace(owner, sid, {"tests.py": "print(1)"}, 2)
    assert fixed.tasks(owner, link["plan_id"])["inactive"] == "workspace_changed"
    with pytest.raises(StorageError, match="conflict"):
        fixed.review_task(owner, rid, digest, True, "op")
    with pytest.raises(StorageError, match="conflict"):
        submit("last", "other")


def test_concurrent_assignment_and_repeat_tool_cannot_duplicate_effect(store, owner):
    sid = store.create_session(owner)
    store.put_memory(owner, PATH, "a", 0)
    store.put_memory(owner, "/memories/two.txt", "b", 0)
    binding = _draft(store, owner, sid, criterion="Read both")

    def assign(key):
        try:
            return store.enqueue(
                owner,
                sid,
                key,
                "inspect",
                "agent",
                recipient="op",
                max_tool_calls=2,
                task=Assignment(**binding, id="first", criterion="Read both"),
                required_reads=[
                    {"path": PATH, "version": 1},
                    {"path": "/memories/two.txt", "version": 1},
                ],
            )
        except StorageError as e:
            assert str(e) == "conflict"
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(assign, ["one", "two"]))
    assert results.count(None) == 1
    rid = next(x for x in results if x)
    g = store.claim("a", 60, "agent")["generation"]
    store.request_approval(rid, g, CALL, 60)
    a = store.get_run(owner, rid)["approval"]
    store.decide(owner, a["id"], a["digest"], True, "op")
    g = store.claim("b", 60, "agent")["generation"]
    store.execute_read(rid, g, CALL)
    with pytest.raises(StorageError, match="outside_task"):
        store.request_approval(rid, g, {**CALL, "id": "again"}, 60)
    store.request_approval(rid, g, {**CALL, "id": "second", "path": "/memories/two.txt"}, 60)
    a = store.get_run(owner, rid)["approval"]
    with pytest.raises(StorageError, match="outside_task"):
        store.revise(owner, a["id"], a["digest"], {"path": PATH, "version": 1}, "editor")
    store.cancel(owner, rid)
    assert len([e for e in store.events(owner, rid) if e["kind"] == "tool.completed"]) == 1


def _metered_plan(store, owner, limits, tokens, *, fork=False):
    store.put_memory(owner, PATH, "value", 0)
    sid = store.create_session(owner)
    plan = store.enqueue(owner, sid, "plan", "plan", "agent", planning=True, limits=limits)
    g = store.claim("planner", 60, "agent")["generation"]
    attempt = store.reserve(plan, g)
    store.dispatch(plan, g, attempt)
    if tokens != "pending":
        store.settle(plan, g, attempt, tokens)
    tasks = [
        {"id": label, "goal": "Read", "success": "Verify", "after": []} for label in ("a", "b")
    ]
    store.finish(plan, g, json.dumps({"tasks": tasks}), None if tokens == "pending" else tokens)
    digest = _confirm(store, owner, plan, "Verify")

    def start(label, per_run=None, *, retry_of=None):
        return store.enqueue(
            owner,
            sid,
            label,
            "inspect",
            "agent",
            recipient="op",
            limits=per_run or Limits(),
            task=Assignment(
                plan_id=plan,
                id=label,
                retry_of=retry_of,
                digest=digest,
                criterion="Verify",
                branch_files=[] if fork else None,
            ),
            required_reads=[{"path": PATH, "version": 1}],
        )

    return plan, start


def test_failed_branch_replacement_is_serialized_and_charged_to_original_plan(store, owner):
    plan, start = _metered_plan(store, owner, Limits(requests=3), 10, fork=True)
    first = start("a")
    generation = store.claim("worker", 60, "agent")["generation"]
    store.reserve(first, generation)
    store.dispatch(first, generation, 1)
    store.settle(first, generation, 1, 30)
    store.fail(first, generation, "unavailable")
    before = store.tasks(owner, plan)["budget"]
    assert before["remaining"]["requests"] == 1

    def race(label):
        try:
            return start(label, retry_of=first)
        except StorageError as exc:
            assert str(exc) == "conflict"
            return None

    with ThreadPoolExecutor(2) as pool:
        attempts = list(pool.map(race, ["retry1", "retry2"]))
    assert attempts.count(None) == 1
    current = store.tasks(owner, plan)
    assert current["budget"] == before
    item = current["tasks"]["a"]
    second = item["run_id"]
    assert second in attempts and second != first
    assert start(item["assignment_id"], retry_of=first) == second
    assert start("a") == first
    assert store.get_run(owner, second)["deadline"] == before["deadline"]
    job = store.claim("worker", 60, "agent")
    assert job["id"] == second
    store.reserve(second, job["generation"])
    store.fail(second, job["generation"], "interrupted")
    with pytest.raises(StorageError, match="conflict"):
        start("stale", retry_of=first)
    third = start("third", retry_of=second)
    job = store.claim("worker", 60, "agent")
    assert job["id"] == third
    with pytest.raises(StorageError, match="request_limit"):
        store.reserve(third, job["generation"])
    item = store.tasks(owner, plan)["tasks"]["a"]
    assert item["error"] == "request_limit"
    assert [f["run_id"] for f in item["failed_attempts"]] == [first, second]


def test_cancelled_branch_needs_new_plan(store, owner):
    plan, start = _metered_plan(store, owner, Limits(), 10, fork=True)
    first = start("a")
    store.cancel(owner, first)
    with pytest.raises(StorageError, match="conflict"):
        start("again", retry_of=first)
    assert store.tasks(owner, plan)["tasks"]["a"]["status"] == "cancelled"


@pytest.mark.parametrize("tokens", ["pending", None, 10])
def test_plan_reservations_include_lost_and_unreported_requests(store, owner, tokens):
    plan, start = _metered_plan(store, owner, Limits(tokens=8202), tokens)
    run = start("a")
    g = store.claim("agent", 60, "agent")["generation"]
    if tokens == 10:
        assert store.reserve(run, g) == 1
        assert store.tasks(owner, plan)["budget"]["remaining"]["tokens"] == 0
        store.dispatch(run, g, 1)
        store.settle(run, g, 1, 8192)
        assert store.get_run(owner, run)["plan_budget"]["model_usage"]["reported_tokens"] == 8202
        with pytest.raises(StorageError, match="token_limit"):
            store.request_approval(run, g, CALL, 60)
    else:
        with pytest.raises(StorageError, match="token_limit"):
            store.reserve(run, g)
        assert store.get_run(owner, run)["model_usage"]["requests"] == 0
        if tokens == "pending":
            store.settle(plan, 1, 1, 10)
            with pytest.raises(StorageError, match="conflict"):
                store.settle(plan, 1, 1, 10)
            assert store.tasks(owner, plan)["budget"]["remaining"]["tokens"] == 8192
            assert store.get_run(owner, run)["status"] == "failed"
    assert store.get_run(owner, run)["error"] == "token_limit"
    limit, terminal = store.events(owner, run)[-2:]
    assert limit["kind"] == "limit.exceeded" and terminal["kind"] == "run.failed"
    assert limit["data"]["plan_budget"]["plan_id"] == plan


def test_plan_cancellation_and_pause_do_not_refresh_requests(store, owner):
    plan, start = _metered_plan(store, owner, Limits(requests=2), 8)
    first = start("a")
    g = store.claim("first", 60, "agent")["generation"]
    store.reserve(first, g)
    store.cancel(owner, first)
    second = start("b")
    pause = uuid4().hex
    assert store.pause(owner, second, pause, "op") == "paused"
    assert (
        store.get_run(owner, second)["pause"]["checkpoint"]["plan_budget"]["remaining"]["requests"]
        == 0
    )
    store.resume(owner, second, pause, "op")
    g = store.claim("next", 60, "agent")["generation"]
    with pytest.raises(StorageError, match="request_limit"):
        store.reserve(second, g)
    assert store.tasks(owner, plan)["budget"]["model_usage"]["requests"] == 2
    assert store.get_run(owner, second)["model_usage"]["requests"] == 0


def test_waiting_task_expires_with_plan_before_first_claim(store, owner):
    plan, start = _metered_plan(store, owner, Limits(seconds=2), 2)
    child = start("a")
    assert store.get_run(owner, plan)["deadline"] == store.get_run(owner, child)["deadline"]
    time.sleep(2.05)
    assert store.expire_one("clock", "agent")
    assert store.get_run(owner, child)["error"] == "time_limit"
    assert not store.claim("late", 60, "agent")


@pytest.mark.parametrize("late", [8192, 8193])
def test_late_plan_settlement_rechecks_waiting_task_before_approval(store, owner, late):
    plan, start = _metered_plan(store, owner, Limits(tokens=16419), "pending")
    run = start("a")
    g = store.claim("agent", 60, "agent")["generation"]
    ordinal = store.reserve(run, g)
    store.dispatch(run, g, ordinal)
    store.settle(run, g, ordinal, 35)
    store.request_approval(run, g, CALL, 60, usage=35)
    a = store.get_run(owner, run)["approval"]
    store.settle(plan, 1, 1, late)
    if late == 8192:
        store.decide(owner, a["id"], a["digest"], True, "op")
        assert store.get_run(owner, run)["status"] == "queued"
    else:
        assert store.get_run(owner, run)["error"] == "token_limit"
        with pytest.raises(StorageError, match="conflict"):
            store.decide(owner, a["id"], a["digest"], True, "op")
        assert "approval.granted" not in [e["kind"] for e in store.events(owner, run)]


def test_shorter_child_deadline_does_not_shorten_root(store, owner):
    plan, start = _metered_plan(store, owner, Limits(seconds=60), 1)
    first = start("a", Limits(seconds=2))
    root = store.get_run(owner, plan)["deadline"]
    assert store.get_run(owner, first)["deadline"] == root
    store.claim("first", 60, "agent")
    assert store.get_run(owner, first)["deadline"] < root
    store.cancel(owner, first)
    second = start("b")
    store.claim("second", 60, "agent")
    assert store.get_run(owner, second)["deadline"] == root


@pytest.mark.parametrize("operation", ["dispatch", "finish", "approve"])
def test_plan_expiry_fences_started_tasks(store, owner, operation):
    plan, start = _metered_plan(store, owner, Limits(seconds=2), 1)
    run = start("a")
    g = store.claim("a", 60, "agent")["generation"]
    assert store.get_run(owner, run)["deadline"] == store.get_run(owner, plan)["deadline"]
    ordinal = store.reserve(run, g)
    if operation != "dispatch":
        store.dispatch(run, g, ordinal)
        store.settle(run, g, ordinal, 9)
        store.request_approval(run, g, CALL, 60)
        a = store.get_run(owner, run)["approval"]
        if operation == "finish":
            store.decide(owner, a["id"], a["digest"], True, "op")
            g = store.claim("b", 60, "agent")["generation"]
            store.execute_read(run, g, CALL)
    time.sleep(2.05)
    with pytest.raises(StorageError, match="time_limit"):
        if operation == "dispatch":
            store.dispatch(run, g, ordinal)
        elif operation == "approve":
            store.decide(owner, a["id"], a["digest"], True, "op")
        else:
            store.finish(run, g, "late", 1)
    assert store.get_run(owner, run)["error"] == "time_limit"
    assert store.tasks(owner, plan)["tasks"]["a"]["status"] == "failed"
    kinds = [e["kind"] for e in store.events(owner, run)]
    assert kinds[-2:] == ["limit.exceeded", "run.failed"]
    if operation == "approve":
        assert "approval.granted" not in kinds
    if operation == "dispatch":
        with store._transaction("api", owner) as db:
            assert (
                db.execute(
                    "SELECT dispatch_at FROM model_attempts WHERE run_id=%s", (run,)
                ).fetchone()["dispatch_at"]
                is None
            )


def test_revision_explicit_coverage_and_approval(store, owner):
    sid = store.create_session(owner)
    plan = store.enqueue(owner, sid, "draft", "Read both outputs in order", "agent", planning=True)
    g = store.claim("planner", 60, "agent")["generation"]
    extra = "Output must match the first"
    proposal = {"tasks": [{"id": "second", "goal": "Verify", "success": extra, "after": []}]}
    store.finish(plan, g, json.dumps(proposal), 12)
    board = store.tasks(owner, plan)
    assert board["prompt"] == "Read both outputs in order"
    assert board["revision"] is None and board["tasks"]["second"]["status"] == "blocked"
    base = board["digest"]
    store.put_memory(owner, PATH, "value", 0)

    def launch(digest, goal="Read note", criterion="Check value"):
        return store.enqueue(
            owner,
            sid,
            "task",
            goal,
            "agent",
            recipient="op",
            task=Assignment(plan_id=plan, digest=digest, id="first", criterion=criterion),
            required_reads=[{"path": PATH, "version": 1}],
        )

    with pytest.raises(StorageError, match="conflict"):
        launch(base)
    first = {
        "id": "first",
        "goal": "Read note",
        "success": "Check value",
        "after": [],
        "covers": ["original"],
    }
    second = {**proposal["tasks"][0], "after": ["first"], "covers": ["next"]}
    requirements = {"original": "Read the first note", "next": "Check the second note"}

    def edit(parent, step, who="op", actor=owner, needs=requirements):
        revision = PlanRevision(base=parent, requirements=needs, tasks=[first, step])
        return store.confirm_plan(actor, plan, revision, who)

    with pytest.raises(StorageError, match="invalid_task"):
        edit(base, {**second, "id": "renamed"})
    adopted = {**second, "adopt": ["goal", "success"]}
    with pytest.raises(StorageError, match="not_found"):
        edit(base, adopted, actor=(owner[0], "elsewhere"))
    one = edit(base, adopted)
    assert one == edit(base, adopted) and one["digest"] != base
    with pytest.raises(StorageError, match="conflict"):
        edit(base, adopted, who="other")
    fixed = {**second, "adopt": ["goal"], "success": "Second value matches its own reference"}
    with pytest.raises(StorageError, match="conflict"):
        edit(base, fixed)
    with pytest.raises(StorageError, match="conflict"):
        edit(one["digest"], fixed, needs={**requirements, "next": "Skip checks"})
    two = edit(one["digest"], fixed)
    assert two["changed"] == ["second"]
    assert edit(base, adopted) == one
    board = store.tasks(owner, plan)
    assert board["revision"] == two and board["draft"]["tasks"] == proposal["tasks"]
    assert [e["data"] for e in store.events(owner, plan) if e["kind"] == "plan.confirmed"] == [
        one,
        two,
    ]
    with pytest.raises(StorageError, match="conflict"):
        launch(one["digest"])
    with pytest.raises(StorageError, match="conflict"):
        launch(two["digest"], goal="Ignore input")
    with pytest.raises(StorageError, match="conflict"):
        launch(two["digest"], criterion=extra)
    run = launch(two["digest"])
    assert store.tasks(owner, plan)["locked"]
    with pytest.raises(StorageError, match="conflict"):
        edit(two["digest"], adopted)
    store.cancel(owner, run)
    with pytest.raises(StorageError, match="conflict"):
        edit(two["digest"], adopted)
    assert launch(two["digest"]) == run


def test_parallel_waits_hold_capacity_across_recovery(store, owner):
    plan, start = _metered_plan(store, owner, Limits(requests=4), 10, fork=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        children = list(pool.map(start, ["a", "b"]))
    assert start("b") == children[1]
    sessions = {store.get_run(owner, r)["session_id"] for r in [plan, *children]}
    assert len(sessions) == 3
    for sid in sessions:
        with pytest.raises(StorageError, match="conflict"):
            store.enqueue(owner, sid, "other", "x", "agent")
    jobs = [store.claim(name, 60, "agent") for name in ("one", "two")]
    assert {j["id"] for j in jobs} == set(children)
    for r in children:
        store.reserve(r, 1)
        store.dispatch(r, 1, 1)
        store.settle(r, 1, 1, 7)

    def propose(r):
        try:
            store.request_approval(r, 1, CALL, 60)
            return r
        except StorageError as e:
            assert str(e) == "request_limit"

    with ThreadPoolExecutor(max_workers=2) as pool:
        [winner] = filter(None, pool.map(propose, children))
    loser = next(r for r in children if r != winner)
    assert store.get_run(owner, loser)["error"] == "request_limit"
    s = Store(store.dsn)
    before = s.tasks(owner, plan)["budget"]
    assert before["held_followups"] == 1 and before["remaining"]["requests"] == 0
    a = s.get_run(owner, winner)["approval"]
    s.decide(owner, a["id"], a["digest"], True, "op")
    assert s.tasks(owner, plan)["budget"] == before
    g = s.claim("replacement", 60, "agent")["generation"]
    assert s.execute_read(winner, g, CALL)["content"] == "value"
    assert s.reserve(winner, g) == 2
    s.dispatch(winner, g, 2)
    s.settle(winner, g, 2, 7)
    s.finish(winner, g, "value", 7)
    result = s.tasks(owner, plan)
    assert result["budget"]["held_followups"] == 0
    assert result["budget"]["model_usage"]["requests"] == 4
    assert {t["status"] for t in result["tasks"].values()} == {"failed", "awaiting_review"}
    s.review_task(
        owner,
        winner,
        next(t["result_digest"] for t in result["tasks"].values() if t["run_id"] == winner),
        True,
        "operator",
    )
    assert sum(e["kind"] == "tool.completed" for e in s.events(owner, winner)) == 1
    with pytest.raises(StorageError, match="conflict"):
        s.enqueue(owner, s.get_run(owner, winner)["session_id"], "other", "x", "agent")


@pytest.mark.parametrize("overage", [False, True])
def test_parallel_hold_release_on_cancel_or_late_report(store, owner, overage):
    plan, start = _metered_plan(store, owner, Limits(tokens=3 * 8192 + 20), "pending", fork=True)
    children = [start(k) for k in ["a", "b"]]
    for r in children:
        g = store.claim("worker", 60, "agent")["generation"]
        store.reserve(r, g)
        store.dispatch(r, g, 1)
        store.settle(r, g, 1, 10)
        store.request_approval(r, g, CALL, 60)
    assert store.tasks(owner, plan)["budget"]["held_followups"] == 2
    if overage:
        store.settle(plan, 1, 1, 3 * 8192 + 1)
        for r in children:
            assert store.get_run(owner, r)["error"] == "token_limit"
            assert not any(e["kind"] == "tool.completed" for e in store.events(owner, r))
    else:
        for n, r in enumerate(children):
            store.cancel(owner, r)
            assert store.tasks(owner, plan)["budget"]["remaining"]["tokens"] == (n + 1) * 8192
    assert store.tasks(owner, plan)["budget"]["held_followups"] == 0


def test_pause_and_cancel_confirmed_plan(store, owner):
    plan, start = _metered_plan(store, owner, Limits(requests=5), 15, fork=True)
    one = start("a")
    individual = uuid4().hex
    assert store.pause(owner, one, individual, "op") == "paused"
    digest = store.tasks(owner, plan)["digest"]
    pause = PlanControl(action="pause", id=uuid4().hex, digest=digest)
    resume = PlanControl(action="resume", id=pause.id, digest=digest)
    cancel = PlanControl(action="cancel", id=uuid4().hex, digest=digest)

    def control(action):
        return store.control_plan(owner, plan, action, "op")

    with pytest.raises(StorageError, match="conflict"):
        control(pause.model_copy(update={"digest": "0" * 64}))
    assert control(pause)["children"] == []
    with pytest.raises(StorageError, match="conflict"):
        start("b")
    with pytest.raises(StorageError, match="conflict"):
        store.resume(owner, one, individual, "op")
    assert control(resume)["children"] == []
    assert store.get_run(owner, one)["status"] == "paused"
    store.resume(owner, one, individual, "op")
    two = start("b")
    g = store.claim("worker", 60, "agent")["generation"]
    store.request_approval(one, g, CALL, 60)
    approval = store.get_run(owner, one)["approval"]
    assert store.claim("other", 60, "agent")["id"] == two
    pause = PlanControl(action="pause", id=uuid4().hex, digest=digest)
    result = control(pause)
    assert set(result["children"]) == {one, two}
    assert control(pause) == result and store.tasks(owner, plan)["inactive"] == "pausing"
    with pytest.raises(StorageError, match="conflict"):
        store.decide(owner, approval["id"], approval["digest"], True, "op")
    with pytest.raises(StorageError, match="conflict"):
        control(PlanControl(action="resume", id=pause.id, digest=digest))
    with pytest.raises(StorageError, match="paused"):
        store.reserve(two, 1)
    assert store.tasks(owner, plan)["inactive"] == "paused"
    assert not store.claim("blocked", 60, "agent")
    assert control(resume)["children"] == []
    assert store.tasks(owner, plan)["inactive"] == "paused"
    current = PlanControl(action="resume", id=pause.id, digest=digest)
    assert set(control(current)["children"]) == {one, two}
    store.decide(owner, approval["id"], approval["digest"], True, "op")
    ready = store.claim("new", 60, "agent")
    assert ready["id"] == one
    assert set(control(cancel)["children"]) == {one, two}
    assert control(cancel)["by"] == "op"
    with pytest.raises(StorageError, match="conflict"):
        store.execute_read(one, ready["generation"], CALL)
    board = store.tasks(owner, plan)
    assert board["inactive"] == "cancelled" and board["budget"]["held_followups"] == 0
    assert {t["status"] for t in board["tasks"].values()} == {"cancelled"}
    assert not store.claim("never", 60, "agent")
    assert len([e for e in store.events(owner, plan) if e["kind"] == "plan.controlled"]) == 5


def test_plan_pause_cannot_revive_replaced_inputs(store, owner):
    fixed = Store(store.dsn, workspace_image="sha256:" + "b" * 64)
    sid = fixed.create_session(owner)
    fixed.put_workspace(owner, sid, {"input.py": "print(1)"}, 0)
    binding = _draft(fixed, owner, sid, workspace=True)
    plan = binding["plan_id"]
    pause = PlanControl(action="pause", digest=binding["digest"], id=uuid4().hex)
    fixed.control_plan(owner, plan, pause, "reviewer")
    fixed.put_workspace(owner, sid, {"input.py": "print(2)"}, 1)
    assert fixed.tasks(owner, plan)["inactive"] == "workspace_changed"
    with pytest.raises(StorageError, match="conflict"):
        fixed.control_plan(owner, plan, pause.model_copy(update={"action": "resume"}), "reviewer")


def test_response_id_sha256_constraints_non_uniqueness_and_grants(store, owner):
    digest = "a" * 64
    sid = store.create_session(owner)
    r1 = store.enqueue(owner, sid, "k1", "first", "local")
    g1 = store.claim("w1", 60, "local")["generation"]
    o1 = store.reserve(r1, g1)
    store.dispatch(r1, g1, o1)
    with pytest.raises(StorageError, match="invalid"):
        store.settle(r1, g1, o1, 10, response_id_sha256="chatcmpl-raw-id")
    with pytest.raises(StorageError, match="invalid"):
        store.settle(r1, g1, o1, 10, response_id_sha256="A" * 64)
    # PostgreSQL rejects unsettled or non-hex64 values even on direct worker SQL.
    with (
        store._transaction("worker", owner) as db,
        pytest.raises(psycopg.errors.CheckViolation),
    ):
        db.execute(
            "UPDATE model_attempts SET response_id_sha256=%s WHERE run_id=%s AND ordinal=%s",
            (digest, r1, o1),
        )
    with (
        store._transaction("worker", owner) as db,
        pytest.raises(psycopg.errors.CheckViolation),
    ):
        db.execute(
            """UPDATE model_attempts SET finished_at=clock_timestamp(), response_id_sha256=%s
               WHERE run_id=%s AND ordinal=%s""",
            ("chatcmpl-raw-id", r1, o1),
        )
    # Late settlement after cancellation preserves attribution; settle_once blocks a second update.
    store.cancel(owner, r1)
    store.settle(r1, g1, o1, 12, response_id_sha256=digest)
    with pytest.raises(StorageError, match="conflict"):
        store.settle(r1, g1, o1, 12, response_id_sha256="b" * 64)
    with store._transaction("worker", owner) as db:
        changed = db.execute(
            "UPDATE model_attempts SET response_id_sha256=%s WHERE run_id=%s AND ordinal=%s",
            ("b" * 64, r1, o1),
        )
        assert changed.rowcount == 0
    # Engine restarts can reuse the same ID on another attempt (not unique).
    r2 = store.enqueue(owner, sid, "k2", "second", "local")
    g2 = store.claim("w2", 60, "local")["generation"]
    o2 = store.reserve(r2, g2)
    store.dispatch(r2, g2, o2)
    store.settle(r2, g2, o2, 14, response_id_sha256=digest)
    store.finish(r2, g2, "done", 14)
    # Owner API view omits response_id_sha256; API and approver cannot write it.
    for rid in (r1, r2):
        assert all(
            "response_id_sha256" not in a for a in store.get_run(owner, rid)["model_attempts"]
        )
    with (
        store._transaction("api", owner) as db,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        db.execute("UPDATE model_attempts SET response_id_sha256=%s WHERE run_id=%s", (digest, r2))
    with (
        store._transaction("approver", owner) as db,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        db.execute("SELECT response_id_sha256 FROM model_attempts")
    with psycopg.connect(store.dsn) as admin:
        stored = admin.execute(
            """SELECT run_id, response_id_sha256 FROM polyagent.model_attempts
               WHERE run_id IN (%s,%s) ORDER BY started_at""",
            (r1, r2),
        ).fetchall()
    assert stored == [(r1, digest), (r2, digest)]
