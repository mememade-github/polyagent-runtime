"""Read only event times, never use task content as latency evidence."""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from secrets import token_hex

import psycopg
import pytest
from fake_inference import text
from fastapi.testclient import TestClient
from test_authorization import instance  # noqa: F401
from test_channels import system  # noqa: F401
from test_partial import PREFIX, hold, partial, stream, submit  # noqa: F401
from test_schedules import History, Query, Receipt, plan, service, tick  # noqa: F401

from polyagent_runtime.latency import report

BACKUP = "2025-03-01T02:00:00+00:00"


def test_population_closed_open_and_unconfirmed(instance):  # noqa: F811
    store, _, _ = instance
    key = token_hex(32)
    owner = ("private-team", "private-user")

    def make(i):
        return store.enqueue(
            owner, None, str(i), "private-task", "demo", recipient="private-destination"
        )

    for i in range(1, 5):
        run = make(i)
        claim = store.claim("reader", 30, "demo")
        assert claim["id"] == run
        if i == 4:
            store.fail(run, claim["generation"], "failure")
        else:
            store.finish(run, claim["generation"], "" if i == 3 else "private-answer", None)
        if i == 1:
            store.acknowledge(owner, run, "private-destination", store.events(owner, run)[-1]["id"])
        with psycopg.connect(store.dsn) as db:
            db.execute(
                """UPDATE polyagent.events SET created_at='2025-03-01 00:59:59+00'::timestamptz+
                (CASE kind WHEN 'run.queued' THEN 0 WHEN 'run.claimed' THEN %s ELSE %s END)*interval '1 second'
                WHERE run_id=%s""",
                (i, i + 5, run),
            )
    pending = make(5)
    dropped = make(6)
    store.cancel(owner, dropped)
    with psycopg.connect(store.dsn) as db:
        db.execute("UPDATE polyagent.runs SET created_at='2025-03-01 00:59:59+00'")
        db.execute("UPDATE polyagent.delivery_receipts SET received_at='2025-03-01 01:00:07+00'")
        db.execute(
            "UPDATE polyagent.events SET created_at='2025-03-01 00:59:59+00' WHERE run_id IN (%s,%s)",
            (pending, dropped),
        )
    snapshot = report(store.dsn, BACKUP, key)
    assert snapshot["snapshot_age_seconds"] > 0
    [row] = snapshot["arrivals"]
    assert row["hour"].hour == 0 and row["accepted"] == 6
    assert row["status"] == {"succeeded": 3, "failed": 1, "queued": 1, "cancelled": 1}
    assert row["first_claim_ms"] == pytest.approx(
        {"n": 4, "p50": 2500, "p95": 3850, "p99": 3970, "max": 4000}
    )
    assert row["first_output_ms"]["n"] == 2 and row["terminal_ms"]["n"] == 5
    assert row["receipt_ms"]["n"] == 1 and row["receipt_ms"]["max"] == 2000
    assert row["unconfirmed_age_ms"]["n"] == 4
    assert row["unclaimed_age_ms"] == row["open_age_ms"]
    assert row["open_age_ms"]["max"] == 3601000
    a, b = snapshot["departures"]
    assert a["hour"].hour == 0 and a["status"] == {"cancelled": 1}
    assert b["hour"].hour == 1 and b["status"] == {"succeeded": 3, "failed": 1}
    assert (
        "private-" not in str(snapshot)
        and pending not in str(snapshot)
        and key not in str(snapshot)
    )
    assert report(store.dsn, BACKUP, key)["arrivals"] == [row]
    assert report(store.dsn, BACKUP, token_hex(32))["arrivals"][0]["owner"] != row["owner"]
    print("one open, five terminals across hours", row["first_claim_ms"], "four missing receipts")
    with psycopg.connect(store.dsn) as db:
        db.execute(
            "UPDATE polyagent.events SET kind='lost' WHERE run_id=%s AND kind='run.queued'",
            (pending,),
        )
    with pytest.raises(ValueError, match="Inconsistent"):
        report(store.dsn, BACKUP, key)


def test_receipt_delay_on_real_timer(service):  # noqa: F811
    start, _, device, _, _, store, fake, worker = service
    key = token_hex(32)
    request = plan(missed="catch_up").model_copy(update={"start": int(time.time()) - 3, "count": 1})
    with TestClient(start()) as client:
        device.send(client, request).raise_for_status()
        assert tick(store)["queued"] == 1
        fake.replies[:] = [text("done")]
        assert worker.once()
        [item] = device.send(client, History(kind="history", revision=1)).raise_for_status().json()
        msg = item["message"]
        reply = device.send(client, Query(message=msg)).raise_for_status().json()
        assert reply["result"] == "done"

        def read():
            [row] = report(store.dsn, datetime.now(UTC).isoformat(), key)["arrivals"]
            assert row["source"] == "scheduled" and row["dispatches"] == row["claims"] == 1
            assert row["due_to_admission_ms"]["max"] >= 3000
            return row

        assert read()["unconfirmed_age_ms"]["n"] == 1
        for _ in range(2):
            device.send(client, Receipt(message=msg, event_id=reply["event_id"])).raise_for_status()
        final = read()
        assert final["unconfirmed_age_ms"] == {"n": 0} and final["receipt_ms"]["n"] == 1
        print("one scheduled result after repeated acknowledgement", final["receipt_ms"])


def test_stream_before_completion_and_incomplete_reader(stream):  # noqa: F811
    store, fake, worker, app, _, _ = stream
    key = token_hex(32)
    hold(fake)
    with ThreadPoolExecutor(1) as pool, app() as c:
        rid = submit(c).raise_for_status().json()["id"]
        work = pool.submit(worker.once)
        try:
            assert fake.held.wait(8)
            assert partial(c, "/runs/" + rid)["data"]["text"] == PREFIX
            [row] = report(store.dsn, datetime.now(UTC).isoformat(), key)["arrivals"]
            assert row["open_age_ms"]["n"] == 1 and row["terminal_ms"] == {"n": 0}
            assert (
                row["first_output_ms"] == row["first_partial_ms"]
                and row["first_output_ms"]["n"] == 1
            )
        finally:
            fake.release.set()
        assert work.result()

    def invoke(dsn, cutoff):
        return subprocess.run(
            [sys.executable, "-m", "polyagent_runtime.latency", cutoff],
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "DATABASE_URL": dsn, "RUNTIME_REPORT_KEY": key},
        )

    now = datetime.now(UTC).isoformat()
    result = invoke(store.dsn, now)
    assert result.returncode == 0, result.stderr
    [finished] = json.loads(result.stdout)["arrivals"]
    assert finished["first_output_ms"] == row["first_output_ms"]
    assert finished["terminal_ms"]["max"] > row["first_output_ms"]["max"]
    with psycopg.connect(store.dsn) as db:
        db.execute("CREATE ROLE limited LOGIN")
        db.execute("GRANT USAGE ON SCHEMA polyagent TO limited")
        db.execute("GRANT SELECT ON ALL TABLES IN SCHEMA polyagent TO limited")
    restricted = psycopg.conninfo.make_conninfo(store.dsn, user="limited")
    for dsn, cutoff in (
        (restricted, now),
        (store.dsn, "2001-01-01T00:00:00Z"),
        (store.dsn, "2100-01-01T00:00:00Z"),
    ):
        refused = invoke(dsn, cutoff)
        assert (
            refused.returncode
            and not refused.stdout
            and key not in refused.stderr
            and rid not in refused.stderr
        )
    print(
        "stream first partial",
        row["first_output_ms"]["max"],
        "terminal",
        finished["terminal_ms"]["max"],
        "filtered reader, stale time and future time refused",
    )


def test_lost_review_is_not_an_empty_sample(instance):  # noqa: F811
    from test_storage import pending_read

    store, _, _ = instance
    key = token_hex(32)
    owner = ("team", "approvals")
    rid, approval = pending_read(store, owner)

    def read():
        [row] = report(store.dsn, datetime.now(UTC).isoformat(), key)["arrivals"]
        return row

    assert read()["first_review_ms"]["n"] == 1
    with psycopg.connect(store.dsn) as db:
        db.execute(
            "UPDATE polyagent.events SET kind='lost' WHERE kind='approval.requested' AND run_id=%s",
            (rid,),
        )
    with pytest.raises(ValueError, match="Inconsistent"):
        read()
    with psycopg.connect(store.dsn) as db:
        db.execute(
            "UPDATE polyagent.events SET kind='approval.requested' WHERE kind='lost' AND run_id=%s",
            (rid,),
        )
    store.decide(owner, approval["id"], approval["digest"], False, "reviewer")
    assert read()["status"] == {"cancelled": 1}
    with psycopg.connect(store.dsn) as db:
        db.execute("UPDATE polyagent.approvals SET digest='wrong' WHERE run_id=%s", (rid,))
    with pytest.raises(ValueError, match="Inconsistent"):
        read()
    print("missing waiting request and mismatched closed review withheld")
