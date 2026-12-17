"""Occupancy belongs to accepted runs, across service processes and owners."""

import time
from concurrent.futures import ThreadPoolExecutor
from secrets import token_urlsafe
from threading import Barrier

import psycopg
import pytest
from fastapi.testclient import TestClient
from test_runtime import auth, person
from test_storage import CALL, _metered_plan, pending_read

from polyagent_runtime.api import create_app
from polyagent_runtime.storage import Limits, StorageError, Store


@pytest.fixture
def queue(tmp_path):
    pgserver = pytest.importorskip("pgserver")
    with pgserver.get_server(tmp_path / "db") as pg:
        store = Store(pg.get_uri())
        store.migrate()
        with psycopg.connect(store.dsn) as db:
            db.execute("""INSERT INTO polyagent.admission_limits(per_tenant,agent,local_runs,demo)
                         VALUES(1,1,1,2)""")
        yield store


def enqueue(store, owner, key="k", mode="demo"):
    return store.enqueue(owner, None, key, "hello", mode, recipient="caller")


def test_two_api_instances_and_replay(queue):
    a, b, c, d = [
        person(t, user) for t, user in [("one", "a"), ("one", "b"), ("two", "a"), ("three", "a")]
    ]
    with psycopg.connect(queue.dsn) as db:
        db.execute("CREATE ROLE submitter LOGIN NOINHERIT")
        db.execute("GRANT polyagent_api,polyagent_approver TO submitter")
    dsn = psycopg.conninfo.make_conninfo(queue.dsn, user="submitter")

    def server():
        return TestClient(create_app(Store(dsn), [a, b, c, d], embedded_worker=False))

    with server() as first, server() as second:

        def post(principal, key="k", prompt="one", client=second):
            return client.post(
                "/runs",
                headers={**auth(principal), "Idempotency-Key": key},
                json={"mode": "demo", "request": {"prompt": prompt}},
            )

        original = post(a, client=first).raise_for_status().json()
        url = "/runs/" + original["id"]
        assert post(b).status_code == 429
        assert post(c).status_code == 202
        busy = post(d)
        assert busy.status_code == 429 and busy.headers["retry-after"] == "1"
        assert busy.json() == {"detail": "queue_full"}
        assert post(a).json() == original
        assert post(a, prompt="changed").status_code == 409
        assert first.get(url, headers=auth(a)).json()["status"] == "queued"
        assert second.get(url, headers=auth(b)).status_code == 404
        with psycopg.connect(queue.dsn) as db:
            for table in ("sessions", "runs", "events"):
                assert db.execute("SELECT count(*) FROM polyagent." + table).fetchone() == (2,)
        assert first.post(url + "/cancel", headers=auth(a)).status_code == 204
        assert post(a).json() == original
        recovered = post(d).raise_for_status().json()
        assert post(d, client=first).json() == recovered
        print(
            "tenant and pool full, retry seconds",
            busy.headers["retry-after"],
            "replay, 409, 404, cancel and refused key reuse checked",
        )
    with psycopg.connect(dsn, autocommit=True) as db:
        db.execute("SET ROLE polyagent_api")
        for sql in (
            "SELECT * FROM polyagent.admission_limits",
            "UPDATE polyagent.admission_limits SET demo=20",
            "SET ROLE polyagent_worker",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                db.execute(sql)


def test_last_place_across_owners_and_modes(queue):
    members = [("same", str(i)) for i in range(12)]

    def race(users, modes):
        barrier = Barrier(len(users))

        def arrive(pair):
            owner, mode = pair
            db = Store(queue.dsn)
            barrier.wait(timeout=15)
            try:
                return owner, enqueue(db, owner, mode=mode)
            except StorageError as error:
                assert str(error) == "queue_full"

        with ThreadPoolExecutor(len(users)) as pool:
            winners = [x for x in pool.map(arrive, zip(users, modes, strict=True)) if x]
        assert len(winners) == 1
        queue.cancel(*winners[0])
        return winners

    race(members, ["demo", "agent", "local"] * 4)
    race([(str(i), "u") for i in range(12)], ["agent"] * 12)
    with psycopg.connect(queue.dsn) as db:
        assert db.execute("SELECT count(*) FROM polyagent.sessions").fetchone() == (2,)
    print("one winner in each race with 12 contenders for one place")


def test_recovery_and_approval_survive_a_full_queue(queue):
    user = ("one", "u")
    other = ("one", "v")
    rid, approval = pending_read(queue, user)
    queue.migrate()
    queue.check(worker=True)
    with pytest.raises(StorageError, match="queue_full"):
        enqueue(queue, other)
    queue.decide(user, approval["id"], approval["digest"], True, "reviewer")
    assert queue.pause(user, rid, "hold", "u") == "paused"
    with pytest.raises(StorageError, match="queue_full"):
        enqueue(queue, other)
    queue.resume(user, rid, "hold", "u")
    first = queue.claim("lost", 1, "demo")
    time.sleep(1.05)
    with pytest.raises(StorageError, match="queue_full"):
        enqueue(queue, other)
    retry = Store(queue.dsn).claim("replacement", 60, "demo")
    assert first["id"] == retry["id"] == rid and retry["generation"] > first["generation"]
    queue.execute_read(rid, retry["generation"], retry["approved"])
    queue.finish(rid, retry["generation"], "ok", None)
    assert queue.get_run(user, rid)["status"] == "succeeded"
    assert enqueue(queue, other)
    assert len([e for e in queue.events(user, rid) if e["kind"] == "tool.completed"]) == 1
    print("approval, pause, resume, expired lease, replacement, one receipt and reuse")


def test_capacity_is_not_released_until_approval_expiry_commits(queue):
    owner = ("one", "a")
    rid, _ = pending_read(queue, owner, ttl=1)
    with pytest.raises(StorageError, match="queue_full"):
        enqueue(queue, ("one", "b"))
    time.sleep(1.05)
    assert queue.expire_one("timer", "demo")
    assert queue.events(owner, rid)[-1]["kind"] == "approval.expired"
    assert enqueue(queue, ("one", "b"))


def test_a_filtered_queue_cannot_appear_empty(queue):
    first, other = person("one"), person("two")
    rid = enqueue(queue, first.owner, mode="agent")
    url = "/runs/" + rid
    with psycopg.connect(queue.dsn) as db:
        db.execute("""CREATE POLICY masked ON polyagent.runs AS RESTRICTIVE FOR SELECT
                   TO polyagent_worker USING (tenant_id <> 'one')""")
    with TestClient(create_app(queue, [first, other], embedded_worker=False)) as client:

        def post():
            return client.post(
                "/runs",
                headers={**auth(other), "Idempotency-Key": "next"},
                json={"mode": "demo", "request": {"prompt": "test"}},
            )

        assert post().status_code == 503
        assert client.get(url, headers=auth(first)).status_code == 200
        assert client.post(url + "/cancel", headers=auth(first)).status_code == 204
        with psycopg.connect(queue.dsn) as db:
            db.execute("ALTER POLICY masked ON polyagent.runs TO polyagent_approver")
            db.execute("ALTER POLICY queue_access ON polyagent.runs USING (false)")
        assert post().status_code == 503
        with psycopg.connect(queue.dsn) as db:
            db.execute("ALTER POLICY queue_access ON polyagent.runs USING (true)")
            db.execute("ALTER POLICY repair_worker ON polyagent.runs USING (NOT repair)")
        assert post().status_code == 503
        with psycopg.connect(queue.dsn) as db:
            db.execute("""ALTER POLICY repair_worker ON polyagent.runs
                       USING (NOT repair OR current_setting('app.repair_worker', true) = 'v1')""")
        assert post().status_code == 202


def test_child_waits_without_restarting_the_plan(queue):
    owner = ("one", "user")
    plan, start = _metered_plan(queue, owner, Limits(), 10, fork=True)
    a = start("a")
    with pytest.raises(StorageError, match="queue_full"):
        start("b")
    assert start("a") == a
    assert queue.tasks(owner, plan)["budget"]["model_usage"]["requests"] == 1
    queue.cancel(owner, a)
    b = start("b")
    assert b != a and start("b") == b
    assert queue.get_run(owner, b)["plan_budget"]["model_usage"]["reported_tokens"] == 10

    job = queue.claim("member", 60, "agent")
    assert job["id"] == b
    g = job["generation"]
    step = queue.reserve(b, g)
    queue.dispatch(b, g, step)
    queue.settle(b, g, step, 5)
    queue.request_approval(b, g, CALL, 60, usage=5)
    approval = queue.get_run(owner, b)["approval"]
    queue.decide(owner, approval["id"], approval["digest"], True, "op")
    new = queue.claim("new", 60, "agent")
    assert new["id"] == b
    assert queue.execute_read(b, new["generation"], CALL)["content"] == "value"
    assert queue.tasks(owner, plan)["budget"]["model_usage"]["reported_tokens"] == 15
    print("child after cancellation, approved read, preserved 10 and added 5 tokens")


def test_one_owner_cannot_fill_the_tenant_with_pending_reviews(queue):
    with psycopg.connect(queue.dsn) as db:
        db.execute("UPDATE polyagent.admission_limits SET per_tenant=3,per_owner=1")
    owner = ("one", "same")
    rid, approval = pending_read(queue, owner)
    queue.migrate()
    with pytest.raises(StorageError, match="queue_full"):
        enqueue(queue, owner, mode="local")
    assert enqueue(queue, ("one", "other"), mode="agent")
    assert enqueue(queue, ("two", "same"), mode="local")
    queue.decide(owner, approval["id"], approval["digest"], True, "reviewer")
    job = queue.claim("renew", 60, "demo")
    assert job["id"] == rid
    queue.execute_read(rid, job["generation"], job["approved"])
    queue.finish(rid, job["generation"], "ok", None)
    assert enqueue(queue, owner, mode="demo")
    print("same user name in another tenant and peer admitted, original approved effect and reuse")


def test_owner_ceiling_race_and_reduction(queue):
    with psycopg.connect(queue.dsn) as db:
        db.execute("UPDATE polyagent.admission_limits SET per_tenant=8,per_owner=2,demo=10")
    owner = ("one", "burst")
    barrier = Barrier(8)

    def arrive(i):
        barrier.wait(timeout=15)
        try:
            return enqueue(Store(queue.dsn), owner, key=f"key{i}")
        except StorageError as exc:
            assert str(exc) == "queue_full"

    with ThreadPoolExecutor(8) as pool:
        out = list(pool.map(arrive, range(8)))
    assert len(set(filter(None, out))) == 2 and out.count(None) == 6
    assert enqueue(queue, ("one", "peer"))
    with psycopg.connect(queue.dsn) as db:
        db.execute("UPDATE polyagent.admission_limits SET per_owner=0")
    for i, rid in enumerate(out):
        if rid:
            assert enqueue(queue, owner, key=f"key{i}") == rid
            queue.cancel(owner, rid)
    with pytest.raises(StorageError, match="queue_full"):
        enqueue(queue, owner, key="fresh")
    print("two places for eight sessions, peer admitted, replay and cancel after reduction")


def test_observe_after_rollback_replay_and_recovery(queue):
    from test_budgets import allocate, install

    key = token_urlsafe()
    a = person("team", "sensitive-name")
    b = person("team", "peer", approve=True)
    path = "/metrics/admissions"
    monitor = {"Authorization": "Bearer " + key}
    install(queue)
    allocate(queue)
    with TestClient(create_app(queue, [a, b], embedded_worker=False)) as client:
        assert client.get(path, headers=monitor).status_code == 404
    for value in (a.id, b.token.get_secret_value(), "", "x" * 130):
        with pytest.raises(ValueError):
            create_app(queue, [a, b], admission_key=value)
    app = create_app(queue, [a, b], admission_key=key, embedded_worker=False)
    with TestClient(app) as client:
        for headers in ({}, auth(a), auth(b), list(monitor.items()) * 2):
            assert client.get(path, headers=headers).status_code == 401
        assert client.post("/sessions", headers=monitor).status_code == 401

        def send(user, prompt="sensitive-prompt"):
            return client.post(
                "/runs",
                headers={**auth(user), "Idempotency-Key": "sensitive-key"},
                json={"mode": "demo", "request": {"prompt": prompt}},
            )

        first = send(a).raise_for_status().json()
        assert send(b).json()["detail"] == "queue_full"
        assert send(a).json() == first
        assert send(a, "changed").status_code == 409
        assert client.post("/runs/" + first["id"] + "/cancel", headers=auth(a)).status_code == 204
        allocate(queue, 0, 0, 0)
        assert send(b).json()["detail"] == "tenant_budget"
        allocate(queue)
        assert send(b).status_code == 202
        with psycopg.connect(queue.dsn) as db:
            assert db.execute("SELECT count(*) FROM polyagent.runs").fetchone() == (2,)
        response = client.get(path, headers=monitor).raise_for_status()
        assert response.headers["Cache-Control"] == "no-store"
        for value in (
            "sensitive",
            a.id,
            b.id,
            first["id"],
            first["session_id"],
            key,
            a.token.get_secret_value(),
        ):
            assert value not in response.text
        assert "polyagent_admission_attempts_total 6" in response.text.splitlines()
        for label, count in {
            "accepted": 2,
            "replayed": 1,
            "queue_full": 1,
            "tenant_budget": 1,
            "conflict": 1,
        }.items():
            line = f'polyagent_admission_outcomes_total{{outcome="{label}"}} {count}'
            assert line in response.text.splitlines()
        print("2 persisted, 1 exact replay, 1 conflict, 1 full queue and 1 budget refusal")
        print("no owner, prompt, submission key, session, run or credential in the scrape")


def test_admission_commit_failure_and_nested_rollback(queue):
    owner = ("one", "test")
    with psycopg.connect(queue.dsn) as db:
        db.execute("""CREATE FUNCTION fail_commit() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'test'; END $$;
        CREATE CONSTRAINT TRIGGER fail_commit AFTER INSERT ON polyagent.runs
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION fail_commit()""")
    with pytest.raises(psycopg.errors.RaiseException):
        enqueue(queue, owner)
    with pytest.raises(RuntimeError, match="abort"), queue._transaction("api", owner) as db:
        with pytest.raises(StorageError, match="invalid"):
            queue.enqueue(owner, None, "new", "hello", "demo", admission=db)
        assert queue.admissions.snapshot()[1] == 1
        queue.enqueue(owner, None, "new", "hello", "demo", recipient="caller", admission=db)
        raise RuntimeError("abort")
    with psycopg.connect(queue.dsn) as db:
        assert db.execute("SELECT count(*) FROM polyagent.runs").fetchone() == (0,)
    _, attempts, outcomes = queue.admissions.snapshot()
    assert attempts == 2 and outcomes["accepted"] == 0
    assert outcomes["nested"] == outcomes["unconfirmed"] == 1
    print("deferred failure and outer rollback left no runs, accepted=0")
