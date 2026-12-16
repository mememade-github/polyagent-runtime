"""Replay a synthetic billing month from worker, gateway and PostgreSQL records."""

import json
from copy import deepcopy

import psycopg
import pytest
from fake_inference import text, tool_call
from test_authorization import (
    OWNER,
    instance,  # noqa: F401
    rules,
    submit,
)

from polyagent_runtime.costs import report

DEPLOYMENT = "e" * 64
USAGE = {
    "total_tokens": 130,
    "prompt_tokens": 100,
    "completion_tokens": 30,
    "prompt_tokens_details": {"cached_tokens": 40},
}
BASIS = {
    "month": "2025-04",
    "backup_utc": "2025-05-03T00:00:00Z",
    "prices": {
        "quarter": "2025-Q2",
        "currency": "USD",
        "deployments": {
            DEPLOYMENT: {
                "input_per_million": "2",
                "cached_per_million": "0.5",
                "output_per_million": "6",
            }
        },
        "gpu_hour": {"internal": "4"},
        "slot_hour": {"executor": "2", "browser": "3"},
        "observation_month": "3",
    },
    "meters": {"internal": {"busy_gpu_seconds": 900, "idle_gpu_seconds": 2700}},
    "completed": [],
    "invoice": None,
}


def estimate(store, basis):
    return report(store.dsn, json.dumps(basis).encode())


def replay(instance):  # noqa: F811
    store, fake, worker = instance
    store.install_policy(rules(fake.url), 0)
    fake.replies[:] = [
        text("private response", usage=USAGE),
        tool_call("{}", name="not_permitted", usage=USAGE),
        text("next", usage=USAGE),
    ]
    ok, bad, next_month = [submit(store, "private input", key=str(i)) for i in range(3)]
    assert all(worker.once() for _ in range(3))
    assert store.get_run(OWNER, bad)["error"] == "policy_tool"
    # Preserve the recorded identities, decisions and usage. Only the calendar
    # is synthetic. Put two dispatches exactly on adjacent UTC boundaries.
    with psycopg.connect(store.dsn) as db:
        db.execute("SET LOCAL TIME ZONE 'UTC'")
        db.execute(
            """UPDATE polyagent.model_attempts SET started_at='2025-03-31 23:59',
           dispatch_at=CASE WHEN run_id=%s THEN timestamptz '2025-05-01' ELSE timestamptz '2025-04-01' END,
           finished_at=CASE WHEN run_id=%s THEN timestamptz '2025-05-01 00:01' ELSE timestamptz '2025-04-02' END""",
            (next_month, next_month),
        )
        db.execute(
            """UPDATE polyagent.events SET created_at=CASE WHEN run_id=%s
                   THEN timestamptz '2025-05-01 00:01' ELSE timestamptz '2025-04-02' END""",
            (next_month,),
        )
    basis = deepcopy(BASIS)
    basis["completed"] = [ok]
    basis["invoice"] = [{"run_id": r, "ordinal": 1, "amount": "0.00032"} for r in [ok, bad]]
    return store, basis, ok, bad, next_month


def test_month_and_pool_accounting(instance):  # noqa: F811
    store, basis, ok, bad, next_month = replay(instance)
    result = estimate(store, basis)
    assert "private" not in str(result) and next_month not in str(result)
    assert result["per_completion"] == result["monthly_estimate"] == "7.00064"
    assert {a["run_id"]: a["run_status"] for a in result["attempts"]} == {
        ok: "succeeded",
        bad: "failed",
    }
    assert [a["comparison"] for a in result["attempts"]] == ["matched", "matched"]
    print("two metered attempts including one failure", result["monthly_estimate"])
    basis["prices"]["deployments"][DEPLOYMENT] = {"pool": "internal"}
    basis["invoice"] = []
    pooled = estimate(store, basis)
    assert pooled["monthly_estimate"] == "7"
    assert all(a["state"] == "pool" and a["amount"] is None for a in pooled["attempts"])
    assert pooled["prices_sha256"] != result["prices_sha256"]
    basis["meters"] = {}
    assert estimate(store, basis)["issues"] == ["missing_gpu_meter"]
    basis["meters"] = BASIS["meters"]
    basis["month"] = "2025-05"
    basis["backup_utc"] = "2025-06-02T00:00:00Z"
    basis["completed"] = []
    following = estimate(store, basis)
    assert [a["run_id"] for a in following["attempts"]] == [next_month]
    assert following["per_completion"] is None and following["completed"] == 0
    assert following["prices_sha256"] == pooled["prices_sha256"]
    assert following["statement_sha256"] != pooled["statement_sha256"]


def test_disputed_costs_and_missing_telemetry(instance):  # noqa: F811
    store, basis, ok, bad, other = replay(instance)
    charges = basis["invoice"]
    charges[0]["amount"] = "2"
    charges[1]["ordinal"] = 2
    dispute = estimate(store, basis)
    assert dispute["monthly_estimate"] is dispute["per_completion"] is None
    assert dispute["known_subtotal"] == "7.00064"
    assert dispute["issues"] == ["extra_charges", "invoice_absent", "invoice_different"]
    assert dispute["extra_charges"] == [charges[1]]
    charges.append(charges[0])
    with pytest.raises(ValueError, match="Duplicate charge"):
        estimate(store, basis)
    basis["invoice"] = None
    for entries in [[ok, ok], [bad], [other]]:
        basis["completed"] = entries
        with pytest.raises(ValueError, match="Ineligible"):
            estimate(store, basis)
    basis["completed"] = None
    with psycopg.connect(store.dsn) as db:
        db.execute("UPDATE polyagent.model_attempts SET cached_tokens=NULL WHERE run_id=%s", (bad,))
    missing = estimate(store, basis)
    assert missing["issues"] == ["missing_cache"]
    assert missing["monthly_estimate"] is None and missing["known_subtotal"] == "7.00032"
    basis["prices"]["deployments"][DEPLOYMENT]["cached_per_million"] = "2"
    assert estimate(store, basis)["monthly_estimate"] == "7.00076"
    with psycopg.connect(store.dsn) as db:
        db.execute("UPDATE polyagent.model_attempts SET tokens=NULL WHERE run_id=%s", (ok,))
    assert estimate(store, basis)["issues"] == ["missing_usage"]
    basis["prices"]["deployments"] = {}
    basis["prices"]["observation_month"] = None
    assert estimate(store, basis)["issues"] == ["missing_observation", "missing_price"]


def test_coverage_and_privileges(instance):  # noqa: F811
    store, basis, *_ = replay(instance)
    with psycopg.connect(store.dsn, autocommit=True) as db:
        db.execute("CREATE ROLE cost_reader LOGIN")
        db.execute("GRANT polyagent_worker TO cost_reader")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        report(
            psycopg.conninfo.make_conninfo(store.dsn, user="cost_reader"),
            json.dumps(basis).encode(),
        )
    with pytest.raises(ValueError, match="snapshot"):
        estimate(store, dict(basis, backup_utc="2025-05-01T00:00:00Z"))
    with pytest.raises(ValueError, match="quarter"):
        estimate(store, dict(basis, month="2025-03"))
    with pytest.raises(ValueError, match="Duplicate field"):
        report(store.dsn, b'{"month":"2025-04","month":"2025-05"}')
    rate = basis["prices"]["deployments"][DEPLOYMENT]
    for extra in [{"pool": "internal"}, {"input_per_million": 0.1}, {"output_per_million": "-1"}]:
        with pytest.raises(ValueError):
            estimate(
                store,
                {
                    **basis,
                    "prices": {**basis["prices"], "deployments": {DEPLOYMENT: {**rate, **extra}}},
                },
            )


def test_guest_across_calendar_boundary(instance):  # noqa: F811
    store, basis, ok, _, _ = replay(instance)
    with psycopg.connect(store.dsn) as db:
        db.execute(
            """INSERT INTO polyagent.guests(run_id,session_id,tenant_id,user_id,call_id,
               generation,container_id,daemon_id,released_at)
               SELECT id,session_id,tenant_id,user_id,'hook',generation,repeat('a',64),'daemon',
                  '2025-05-01 00:00:02+00' FROM polyagent.runs WHERE id=%s""",
            (ok,),
        )
        db.execute(
            """INSERT INTO polyagent.events(run_id,session_id,tenant_id,user_id,seq,
                 kind,data,generation,actor,policy_version,created_at)
               SELECT id,session_id,tenant_id,user_id,500,'hook.started','{"call_id":"hook"}',
                  generation,'worker','v1','2025-04-30 23:59:59+00'
               FROM polyagent.runs WHERE id=%s""",
            (ok,),
        )
    first = estimate(store, basis)
    assert first["slots"][0]["slot_microseconds"] == 1_000_000
    basis.update(month="2025-05", backup_utc="2025-06-01T00:00:00Z", completed=None, invoice=None)
    second = estimate(store, basis)
    assert second["slots"][0]["slot_microseconds"] == 2_000_000
    assert second["monthly_estimate"] == "7.001431111111111111"
    basis["prices"]["slot_hour"] = {}
    missing = estimate(store, basis)
    assert missing["issues"] == ["missing_slot_price"] and missing["monthly_estimate"] is None


def test_route_failure_with_usage(instance):  # noqa: F811
    store, fake, worker = instance
    store.install_policy(rules(fake.url), 0)
    fake.replies[:] = [text("boundary", usage=USAGE)]
    fake.route_headers[0] = ("x-litellm-model-id", "a" * 64)
    failed = submit(store)
    assert worker.once()
    assert store.get_run(OWNER, failed)["error"] == "deployment_mismatch"
    with psycopg.connect(store.dsn) as db:
        db.execute("UPDATE polyagent.events SET created_at='2025-04-30 23:59:56+00'")
        db.execute("""UPDATE polyagent.model_attempts SET started_at='2025-04-30 23:59:56+00',
                     dispatch_at='2025-04-30 23:59:57+00',finished_at='2025-05-02 12:00+00'""")
    result = estimate(store, BASIS)
    assert result["issues"] == ["deployment_mismatch"] and result["monthly_estimate"] is None
    assert result["attempts"][0]["tokens"] == 130
    with psycopg.connect(store.dsn) as db:
        db.execute("UPDATE polyagent.model_attempts SET policy_seq=NULL")
    broken = estimate(store, BASIS)
    assert "missing_ledger_rows" in broken["issues"] and broken["monthly_estimate"] is None
    assert [e["kind"] for e in broken["unmatched_events"]] == ["policy.model"]
