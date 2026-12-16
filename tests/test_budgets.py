"""Exercise optional monthly reservations against the live queue and attempt ledger."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from test_runtime import auth, person
from test_storage import _metered_plan

from polyagent_runtime.api import create_app
from polyagent_runtime.storage import Limits, StorageError, Store

ONE = Limits(seconds=30, requests=1, tokens=8192)
SQL = Path(__file__).parents[1] / "deploy" / "budgets.sql"


def install(store):
    with psycopg.connect(store.dsn, autocommit=True) as db:
        db.execute("CREATE ROLE polyagent_budget NOLOGIN")
        db.execute(SQL.read_text())


def allocate(store, seconds=3600, requests=32, tokens=262144):
    with psycopg.connect(store.dsn) as db:
        db.execute(
            """INSERT INTO polyagent.tenant_budgets VALUES ('team',%s,%s,%s)
                   ON CONFLICT(tenant_id) DO UPDATE SET seconds=excluded.seconds,
                   requests=excluded.requests,tokens=excluded.tokens""",
            (seconds, requests, tokens),
        )


def usage(store, month=None):
    with psycopg.connect(store.dsn, row_factory=dict_row) as db:
        return {
            r["root_id"]: r
            for r in db.execute(
                """SELECT * FROM polyagent.budget_usage(
                'team',coalesce(%s,date_trunc('month',now() AT TIME ZONE 'UTC')::date))""",
                (month,),
            )
        }


@pytest.fixture
def budget(tmp_path):
    pgserver = pytest.importorskip("pgserver")
    with pgserver.get_server(tmp_path / "db") as pg:
        store = Store(pg.get_uri())
        store.migrate()
        install(store)
        yield store


def submit(store, user, limits=ONE, key="work"):
    return store.enqueue(("team", user), None, key, "hello", "local", recipient=user, limits=limits)


def test_each_axis_across_users_and_recovery(budget):
    people = [person("team", user) for user in ("a", "b")]
    allocate(budget, 30, 1, 8192)
    with TestClient(create_app(budget, people, embedded_worker=False)) as client:

        def post(who, limits=ONE):
            return client.post(
                "/runs",
                headers={**auth(people[who]), "Idempotency-Key": "new"},
                json={"mode": "demo", "request": {"prompt": "test", "limits": limits.model_dump()}},
            )

        original = post(0).raise_for_status().json()
        for caps in [(59, 2, 16384), (60, 1, 16384), (60, 2, 16383)]:
            allocate(budget, *caps)
            blocked = post(1)
            assert blocked.status_code == 429 and blocked.json() == {"detail": "tenant_budget"}
            assert "retry-after" not in blocked.headers
            assert post(0).json() == original
            assert post(0, Limits(seconds=29)).status_code == 409
            assert len(usage(budget)) == 1
        allocate(budget, 60, 2, 16384)
        assert post(1).status_code == 202
        allocate(budget, 0, 0, 0)
        assert post(1).status_code == 202
        assert (
            client.post("/runs/" + original["id"] + "/cancel", headers=auth(people[0])).status_code
            == 204
        )
        assert usage(budget)[original["id"]]["allocated_seconds"] == 0
        print(
            "three independent refusals, exact fit, replay under reduction and unclaimed cancellation"
        )


def test_lost_response_and_late_settlement(budget):
    allocate(budget, requests=3, tokens=8202)
    rid = submit(budget, "a")
    g = budget.claim("first", 60, "local")["generation"]
    step = budget.reserve(rid, g)
    budget.dispatch(rid, g, step)
    budget.cancel(("team", "a"), rid)
    assert usage(budget)[rid]["unresolved"] == 8192
    with pytest.raises(StorageError, match="tenant_budget"):
        submit(budget, "b")
    replacement = Store(budget.dsn)
    replacement.settle(rid, g, step, 10)
    paid = usage(budget)[rid]
    assert paid["allocated_tokens"] == paid["reported"] == 10 and paid["unresolved"] == 0
    assert 1 <= paid["allocated_seconds"] <= 30
    b = submit(replacement, "b")
    claim = replacement.claim("second", 60, "local")["generation"]
    attempt = replacement.reserve(b, claim)
    replacement.dispatch(b, claim, attempt)
    replacement.settle(b, claim, attempt, None)
    replacement.fail(b, claim, "missing")
    assert usage(budget)[b]["unresolved"] == 8192 and usage(budget)[b]["reported"] is None
    with pytest.raises(StorageError, match="tenant_budget"):
        submit(budget, "c")
    print(
        "cancelled after dispatch holds 8192, late settlement 10, second missing report holds 8192"
    )


def test_plan_and_children_share_one_allocation(budget):
    allocate(budget, requests=4, tokens=20000)
    plan, start = _metered_plan(
        budget, ("team", "a"), Limits(requests=4, tokens=20000), 10, fork=True
    )
    child = start("a")
    assert start("a") == child
    with pytest.raises(StorageError, match="tenant_budget"):
        submit(budget, "b")
    row = usage(budget)[plan]
    assert row["held"] and row["attempts"] == 1 and row["allocated_tokens"] == 20000
    claim = budget.claim("task", 60, "agent")
    assert claim["id"] == child
    turn = budget.reserve(child, claim["generation"])
    budget.dispatch(child, claim["generation"], turn)
    budget.settle(child, claim["generation"], turn, 20)
    budget.cancel(("team", "a"), child)
    assert len(usage(budget)) == 1 and usage(budget)[plan]["reported"] == 30
    print("one plan allocation, approved children share it, root and child reports total 30")


def test_same_tenant_last_allowance(budget):
    allocate(budget, requests=1)
    barrier = Barrier(8)

    def enqueue(i):
        barrier.wait(timeout=15)
        try:
            return submit(Store(budget.dsn), str(i))
        except StorageError as e:
            assert str(e) == "tenant_budget"

    with ThreadPoolExecutor(8) as pool:
        winners = list(filter(None, pool.map(enqueue, range(8))))
    assert len(winners) == 1 and list(usage(budget)) == winners
    print("one winner for last request among eight users", winners[0])


def test_budget_visibility_and_service_access(budget):
    allocate(budget)
    first = submit(budget, "a")
    with psycopg.connect(budget.dsn) as db:
        db.execute("""CREATE POLICY masked ON polyagent.model_attempts AS RESTRICTIVE
                    FOR SELECT TO polyagent_budget USING(false)""")
    with pytest.raises(psycopg.errors.RaiseException, match="Incomplete budget visibility"):
        submit(budget, "b")
    assert budget.get_run(("team", "a"), first)["status"] == "queued"
    budget.cancel(("team", "a"), first)
    with psycopg.connect(budget.dsn, autocommit=True) as db:
        for role in ("polyagent_api", "polyagent_approver", "polyagent_worker"):
            db.execute("SET ROLE " + role)
            for command in (
                "SELECT * FROM polyagent.tenant_budgets",
                "SELECT * FROM polyagent.budget_usage('team',current_date)",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    db.execute(command)
            db.execute("RESET ROLE")
    assert budget.enqueue(("independent", "a"), None, "work", "hello", "demo", recipient="op")


def test_utc_window_and_overrun_after_cancellation(budget):
    allocate(budget, requests=1, tokens=8192)
    rid = submit(budget, "a")
    gen = budget.claim("worker", 60, "local")["generation"]
    step = budget.reserve(rid, gen)
    budget.dispatch(rid, gen, step)
    budget.cancel(("team", "a"), rid)
    # Synthetic root clock. Settlement arrives in a later month.
    with psycopg.connect(budget.dsn) as db:
        db.execute(
            """UPDATE polyagent.runs SET created_at='2025-01-31 23:59:59+00',
                  deadline='2025-02-01 00:00:30+00' WHERE id=%s""",
            (rid,),
        )
        db.execute(
            """UPDATE polyagent.events SET created_at='2025-02-01 00:00:05+00'
                   WHERE run_id=%s AND kind='run.cancelled'""",
            (rid,),
        )
    previous = usage(budget, "2025-01-01")[rid]
    assert previous["allocated_seconds"] == 5 and previous["unresolved"] == 8192
    assert not usage(budget, "2025-02-01")
    current = submit(budget, "b")
    budget.settle(rid, gen, step, 8195)
    prior = usage(budget, "2025-01-01")[rid]
    assert prior["allocated_tokens"] == 8195 and prior["unresolved"] == 0
    assert list(usage(budget)) == [current]
    print(
        "January root, February cancellation after 5s, later settlement 8195 retained on January root"
    )


def test_approval_wait_is_charged(budget):
    from test_storage import pending_read

    allocate(budget)
    owner = ("team", "a")
    rid, review = pending_read(budget, owner)
    assert usage(budget)[rid]["allocated_seconds"] == 3600
    with psycopg.connect(budget.dsn) as db:
        db.execute("SELECT pg_sleep(1.05)")
    budget.decide(owner, review["id"], review["digest"], False, "reviewer")
    final = usage(budget)[rid]
    assert final["allocated_seconds"] >= 2 and not final["held"]
    print("charged elapsed seconds including approval", final["allocated_seconds"])


def test_correction_billed_once_and_no_rejected_submission_at_gateway(budget):
    from fake_inference import FakeInference, text, tool_call

    from polyagent_runtime.gateway import Gateway
    from polyagent_runtime.runner import Worker

    allocate(budget, requests=2, tokens=16384)
    owner = ("team", "a")
    with FakeInference(
        "key",
        replies=[
            tool_call("{}", usage={"total_tokens": 38}),
            text("ok", usage={"total_tokens": 17}),
        ],
    ) as fake:
        rid = budget.enqueue(
            owner,
            None,
            "key",
            "hello",
            "agent",
            recipient="a",
            limits=Limits(requests=2, tokens=16384),
        )
        worker = Worker(budget, Gateway(fake.url, fake.model, "key"), "agent")
        assert worker.once()
        final = usage(budget)[rid]
        assert budget.get_run(owner, rid)["result"] == "ok"
        assert (
            final["allocated_tokens"] == 55
            and final["attempts"] == final["allocated_requests"] == 2
        )
        with pytest.raises(StorageError, match="tenant_budget"):
            submit(budget, "other")
        assert not worker.once() and len(fake.requests) == 2
        print("two scripted HTTP calls, one correction, 55 charged tokens, no third request")


def test_plan_retains_capacity_while_expired_child_waits_for_reaping(budget):
    allocate(budget, seconds=3600, requests=4, tokens=20000)
    plan, start = _metered_plan(
        budget, ("team", "a"), Limits(seconds=15, requests=4, tokens=20000), 10, fork=True
    )
    child = start("a")
    with psycopg.connect(budget.dsn) as db:
        db.execute(
            "UPDATE polyagent.runs SET deadline=clock_timestamp()-interval '1 second' WHERE id IN (%s,%s)",
            (plan, child),
        )
    assert usage(budget)[plan]["held"]
    with pytest.raises(StorageError, match="tenant_budget"):
        submit(budget, "b")
    assert budget.expire_one("timer", "agent")
    assert not usage(budget)[plan]["held"]
    assert usage(budget)[plan]["allocated_tokens"] == 10
    assert submit(budget, "b")


def test_owner_allowances_across_sessions_and_null_defaults(budget):
    allocate(budget, 120, 4, 32768)
    a = submit(budget, "a")
    for caps in [(59, None, None), (None, 1, None), (None, None, 16383)]:
        with psycopg.connect(budget.dsn) as db:
            db.execute(
                "UPDATE polyagent.tenant_budgets SET owner_seconds=%s,owner_requests=%s,owner_tokens=%s",
                caps,
            )
        with pytest.raises(StorageError, match="tenant_budget"):
            submit(budget, "a", key="again")
        assert submit(budget, "a") == a
    b = submit(budget, "b")
    with psycopg.connect(budget.dsn, autocommit=True) as db:
        db.execute(SQL.read_text())
        assert db.execute("SELECT owner_tokens FROM polyagent.tenant_budgets").fetchone() == (
            16383,
        )
        db.execute("UPDATE polyagent.tenant_budgets SET owner_tokens=16384")
    assert submit(budget, "a", key="again")
    with pytest.raises(StorageError, match="tenant_budget"):
        submit(budget, "a", key="third")
    assert submit(budget, "b", key="again")
    with pytest.raises(StorageError, match="tenant_budget"):
        submit(budget, "c")
    budget.cancel(("team", "b"), b)
    assert submit(budget, "c")
    print("owner seconds, attempts, tokens enforced separately and total still enforced")


def test_owner_holds_unresolved_reports_and_children_only_once(budget):
    allocate(budget, 7200, 8, 40000)
    with psycopg.connect(budget.dsn) as db:
        db.execute("UPDATE polyagent.tenant_budgets SET owner_tokens=20000,owner_requests=4")
    plan, start = _metered_plan(
        budget, ("team", "a"), Limits(requests=4, tokens=20000), 10, fork=True
    )
    child = start("a")
    assert start("a") == child and list(usage(budget)) == [plan]
    with pytest.raises(StorageError, match="tenant_budget"):
        submit(budget, "a")
    first = submit(budget, "b", Limits(seconds=30, requests=1, tokens=12000))
    gen = budget.claim("local", 60, "local")["generation"]
    step = budget.reserve(first, gen)
    budget.dispatch(first, gen, step)
    budget.cancel(("team", "b"), first)
    more = Limits(seconds=30, requests=1, tokens=12000)
    with pytest.raises(StorageError, match="tenant_budget"):
        submit(budget, "b", more, key="second")
    assert usage(budget)[first]["unresolved"] == 8192
    budget.settle(first, gen, step, 55)
    assert submit(budget, "b", more, key="second")
    print("one plan hold and another owner with 8192 unresolved, late 55 allows second root")
