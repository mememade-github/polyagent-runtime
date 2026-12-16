"""Collect real attempt records with a dedicated PostgreSQL login."""

import secrets
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from polyagent_runtime.metrics import create_app
from polyagent_runtime.storage import Limits, StorageError, Store

OWNER = ("private-org", "private-user")


def prepare(dsn):
    store = Store(dsn)
    store.migrate()
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute("CREATE ROLE polyagent_metrics NOLOGIN")
        admin.execute("CREATE ROLE monitor LOGIN NOINHERIT")
        admin.execute("GRANT polyagent_metrics TO monitor")
        admin.execute((Path(__file__).parents[1] / "deploy" / "metrics.sql").read_text())
    return store, psycopg.conninfo.make_conninfo(dsn, user="monitor")


def populate(store):
    def claim(key, mode="local", limit=None):
        rid = store.enqueue(
            OWNER,
            None,
            key,
            "private prompt",
            mode,
            recipient="submitter",
            limits=limit or Limits(),
        )
        job = store.claim("sender", 60, mode)
        assert job["id"] == rid
        return rid, job["generation"]

    def meter(run, total):
        step = store.reserve(*run)
        store.dispatch(*run, step)
        store.settle(*run, step, total)

    unknown = claim("unknown", "agent")
    meter(unknown, None)
    store.fail(*unknown, "missing")
    ok = claim("done")
    meter(ok, 12)
    meter(ok, 9)
    meter(ok, None)
    store.finish(*ok, "private reply", 21, usage_partial=True)
    failure = claim("limited", "local", Limits(requests=1))
    meter(failure, 3)
    with pytest.raises(StorageError, match="request_limit"):
        store.reserve(*failure)
    lost = claim("lost")
    step = store.reserve(*lost)
    store.dispatch(*lost, step)
    waiting = claim("reserved")
    store.reserve(*waiting)
    queued = store.enqueue(
        ("private-org", "other"), None, "queued", "another", "local", recipient="submitter"
    )
    return [r[0] for r in (unknown, ok, failure, lost, waiting)] + [queued]


def test_metrics_scope_and_accounting(tmp_path):
    pgserver = pytest.importorskip("pgserver")
    with pgserver.get_server(tmp_path / "pg") as db:
        store, dsn = prepare(db.get_uri())
        key = secrets.token_urlsafe()
        with TestClient(create_app(db.get_uri(), key)) as unsafe:
            assert (
                unsafe.get("/metrics", headers={"Authorization": "Bearer " + key}).status_code
                == 503
            )
        with TestClient(create_app(dsn, key)) as c:
            auth = {"Authorization": "Bearer " + key}
            assert c.get("/metrics").status_code == 401
            assert c.get("/metrics", headers={"Authorization": "Bearer bad"}).status_code == 401
            assert c.get("/metrics", headers=list(auth.items()) * 2).status_code == 401
            assert c.get("/metrics", headers=auth).is_success
            ids = populate(store)
            answer = c.get("/metrics", headers=auth)
            assert answer.is_success
            lines = answer.text.splitlines()
            for fragment in ("private", *ids, key):
                assert fragment not in answer.text
            for metric, value in {
                "runs": 5,
                "queued": 1,
                "failed": 1,
                "succeeded": 1,
                "running": 2,
                "limit_events": 1,
                "reservations": 6,
                "dispatched": 5,
                "unsent": 1,
                "outstanding": 1,
                "reported": 3,
                "reported_tokens": 24,
                "reserved_tokens": 24576,
                "unreported": 1,
                "first_claims": 4,
                "settlements": 4,
                "missing_records": 0,
            }.items():
                assert f'polyagent_{metric}{{workload="local"}} {value}' in lines
            assert 'polyagent_unreported{workload="agent"} 1' in lines
            assert 'polyagent_reported_tokens{workload="agent"}' not in answer.text
            for age in (
                "oldest_open_seconds",
                "oldest_outstanding_seconds",
                "oldest_unclaimed_seconds",
            ):
                samples = [line for line in lines if line.startswith("polyagent_" + age + "{")]
                assert len(samples) == 1 and 'workload="local"' in samples[0]
                assert float(samples[0].split()[-1]) > 0
            print(
                "confirmed", *[line for line in lines if "tokens{" in line or "unreported{" in line]
            )
            with psycopg.connect(dsn, autocommit=True) as probe:
                probe.execute("SET ROLE polyagent_metrics")
                for command in [
                    "SELECT data FROM polyagent.events",
                    "SELECT user_id FROM polyagent.runs",
                    "SELECT body FROM polyagent.model_policies",
                    "SELECT content FROM polyagent.memories",
                    "UPDATE polyagent.runs SET status='cancelled' WHERE false",
                    "SET ROLE polyagent_worker",
                ]:
                    with pytest.raises(psycopg.errors.InsufficientPrivilege):
                        probe.execute(command)
            with psycopg.connect(db.get_uri()) as admin:
                admin.execute("""
                    CREATE POLICY filtered_metrics ON polyagent.model_attempts
                    AS RESTRICTIVE FOR SELECT TO PUBLIC USING (false)""")
            masked = c.get("/metrics", headers=auth)
            print(
                "filtered status",
                masked.status_code,
                "retained reservations shown",
                "polyagent_reservations" in masked.text,
            )
            assert masked.status_code == 503
            with psycopg.connect(db.get_uri()) as admin:
                admin.execute(
                    "ALTER POLICY filtered_metrics ON polyagent.model_attempts TO polyagent_api"
                )
            assert c.get("/metrics", headers=auth).is_success
            with psycopg.connect(db.get_uri()) as admin:
                admin.execute("ALTER POLICY metrics_read ON polyagent.events USING (false)")
            assert c.get("/metrics", headers=auth).status_code == 503
