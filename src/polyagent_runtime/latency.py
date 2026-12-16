"""Summarize a protected, offline copy of the run ledger by UTC hour and owner."""

import argparse
import hmac
import json
import os
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime
from itertools import groupby
from operator import itemgetter
from statistics import quantiles

import psycopg
from psycopg.rows import dict_row

# Missing requests would remove waits from the sample even after a decision.
# Include replacement proposals in the reconciliation but time the first request.
MISSING_REVIEW = """
SELECT EXISTS (
    SELECT FROM approvals a FULL JOIN (
        SELECT run_id,data->>'id' AS id,data->>'digest' AS digest
        FROM events WHERE kind IN ('approval.requested','input.requested','approval.revised')
    ) e USING(run_id,id,digest)
    WHERE e.id IS NULL OR a.id IS NULL
) AS missing
"""

# One row per admission. Aggregate marks before joining receipts or attempts.
# The reader needs access to event data, but projects no payload into Python.
RUNS = """
WITH marks AS (
    SELECT run_id, count(*) FILTER (WHERE kind='run.queued') AS submissions,
           min(created_at) AS earliest, max(created_at) AS latest,
           count(*) FILTER (WHERE kind='run.claimed') AS claims,
           min(created_at) FILTER (WHERE kind='run.claimed') AS claimed,
           min(created_at) FILTER (WHERE kind='model.partial') AS partial,
           min(created_at) FILTER (WHERE kind IN ('approval.requested','input.requested')) AS review,
           count(*) FILTER (WHERE kind='limit.exceeded') AS limits,
           count(*) FILTER (WHERE kind='model.overload') AS overloads,
           bool_or(kind='run.succeeded' AND coalesce(data->>'result','')<>'') AS has_result
    FROM events GROUP BY run_id
), attempts AS (
    SELECT run_id, count(dispatch_at) AS dispatches,
           max(greatest(started_at,dispatch_at,finished_at)) AS last_attempt
    FROM model_attempts GROUP BY run_id
), terminal AS (
    SELECT run_id, count(*) AS endings, max(id) AS event_id, max(created_at) AS ended,
        max(CASE kind WHEN 'run.succeeded' THEN 'succeeded' WHEN 'run.failed' THEN 'failed'
            ELSE 'cancelled' END) AS outcome FROM events WHERE kind IN
        ('run.succeeded','run.failed','run.cancelled','approval.expired','approval.rejected')
    GROUP BY run_id
), scheduled AS (
    SELECT run_id, count(*) AS occurrences, min(due) AS due FROM occurrences
    WHERE run_id IS NOT NULL GROUP BY run_id
)
SELECT date_trunc('hour',r.created_at) AS hour,r.tenant_id,r.user_id,r.mode,
    CASE WHEN q.data->'channel' ? 'schedule' THEN 'scheduled'
         WHEN q.data ? 'channel' THEN 'channel'
         WHEN r.plan_id IS NOT NULL THEN 'task' ELSE 'direct' END AS source,
    r.workspace_image IS NOT NULL AS workspace, r.created_at AS admitted,
    r.status,r.generation,m.submissions,m.earliest,m.latest,m.claims,m.claimed,
    m.partial,m.review,m.limits,m.overloads,m.has_result,coalesce(a.dispatches,0) AS dispatches,a.last_attempt,
    t.endings,t.ended,t.outcome,d.received_at,
    q.data ? 'recipient' AS addressed,
    (t.event_id=d.event_id AND q.data->>'recipient'=d.recipient) AS matched,
    s.occurrences,to_timestamp(s.due) AS due
FROM runs r LEFT JOIN marks m ON m.run_id=r.id
LEFT JOIN events q ON q.run_id=r.id AND q.kind='run.queued'
LEFT JOIN terminal t ON t.run_id=r.id
LEFT JOIN attempts a ON a.run_id=r.id
LEFT JOIN delivery_receipts d ON d.run_id=r.id
LEFT JOIN scheduled s ON s.run_id=r.id
ORDER BY hour,r.tenant_id,r.user_id,r.mode,source,workspace
"""
KEY = itemgetter("hour", "tenant_id", "user_id", "mode", "source", "workspace")
TERMINAL = ("succeeded", "failed", "cancelled")


def distribution(intervals):
    ms = [value.total_seconds() * 1000 for value in intervals if value is not None]
    if not ms:
        return {"n": 0}
    if min(ms) < 0:
        raise ValueError("Clock reversal")
    cuts = quantiles(ms, n=100, method="inclusive") if len(ms) > 1 else ms * 99
    return {"n": len(ms), "p50": cuts[49], "p95": cuts[94], "p99": cuts[98], "max": max(ms)}


def check(row, backup):
    terminal = row["status"] in TERMINAL
    if (
        row["submissions"] != 1
        or row["claims"] != row["generation"]
        or (row["status"] in ("running", "awaiting_approval", "succeeded") and not row["claims"])
        or (row["status"] == "awaiting_approval" and not row["review"])
        or row["mode"] not in ("demo", "local", "agent")
        or row["earliest"] < row["admitted"]
        or max(
            row["latest"], row["last_attempt"] or row["latest"], row["received_at"] or row["latest"]
        )
        > backup
        or (row["endings"] or 0) != int(terminal)
        or (terminal and row["outcome"] != row["status"])
        or (row["received_at"] and not row["matched"])
        or (row["occurrences"] or 0) != int(row["source"] == "scheduled")
        or any(
            instant
            and (
                not row["claimed"]
                or instant < row["claimed"]
                or (terminal and instant > row["ended"])
            )
            for instant in (row["partial"], row["review"], row["claimed"])
        )
    ):
        raise ValueError("Inconsistent ledger")


def elapsed(batch, field):
    return distribution(row[field] - row["admitted"] for row in batch if row[field])


def summarize(rows, backup, key):
    arrivals = []
    departures = defaultdict(Counter)
    for (hour, tenant, user, mode, source, workspace), group in groupby(rows, KEY):
        ident = hmac.digest(key, json.dumps([tenant, user]).encode(), "sha256").hex()
        batch = list(group)
        for row in batch:
            check(row, backup)
            if ended := row["ended"]:
                when = ended.replace(minute=0, second=0, microsecond=0)
                departures[(when, ident, mode, source, workspace)][row["status"]] += 1

        arrivals.append(
            {
                "hour": hour,
                "owner": ident,
                "mode": mode,
                "source": source,
                "workspace": workspace,
                "accepted": len(batch),
                "status": Counter(row["status"] for row in batch),
                **{
                    name: sum(row[name] for row in batch)
                    for name in ("claims", "dispatches", "limits", "overloads")
                },
                "due_to_admission_ms": distribution(
                    row["admitted"] - row["due"] for row in batch if row["due"]
                ),
                "first_claim_ms": elapsed(batch, "claimed"),
                "first_partial_ms": elapsed(batch, "partial"),
                "first_review_ms": elapsed(batch, "review"),
                "terminal_ms": elapsed(batch, "ended"),
                "first_output_ms": distribution(
                    (row["partial"] or row["ended"]) - row["admitted"]
                    for row in batch
                    if row["partial"] or row["has_result"]
                ),
                "unclaimed_age_ms": distribution(
                    backup - row["admitted"]
                    for row in batch
                    if not row["claimed"] and not row["ended"]
                ),
                "open_age_ms": distribution(
                    backup - row["admitted"] for row in batch if not row["ended"]
                ),
                "receipt_ms": distribution(
                    row["received_at"] - row["ended"] for row in batch if row["received_at"]
                ),
                "unconfirmed_age_ms": distribution(
                    backup - row["ended"]
                    for row in batch
                    if row["addressed"] and row["ended"] and not row["received_at"]
                ),
                "unaddressed": sum(not row["addressed"] for row in batch),
            }
        )
    return {
        "arrivals": arrivals,
        "departures": [
            {
                "hour": hour,
                "owner": owner,
                "mode": mode,
                "source": source,
                "workspace": workspace,
                "status": counts,
            }
            for (hour, owner, mode, source, workspace), counts in sorted(departures.items())
        ],
    }


def report(dsn, backup_utc, secret):
    if not re.fullmatch("[0-9a-f]{64}", secret):
        raise ValueError("Expected a private 32-byte hex key")
    backup = datetime.fromisoformat(backup_utc)
    if backup.tzinfo != UTC:
        raise ValueError("Expected a UTC backup point")
    with psycopg.connect(dsn, row_factory=dict_row) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        db.execute("SET LOCAL row_security=off")
        db.execute("SET LOCAL search_path TO pg_catalog,polyagent,pg_temp")
        db.execute("SET LOCAL TIME ZONE 'UTC'")
        reading = db.execute("SELECT now() AS reading").fetchone()["reading"]
        if backup > reading:
            raise ValueError("Future backup point")
        if db.execute(MISSING_REVIEW).fetchone()["missing"]:
            raise ValueError("Inconsistent review ledger")
        with db.cursor(name="hourly") as rows:
            rows.execute(RUNS)
            result = summarize(rows, backup, bytes.fromhex(secret))
    return {
        "backup_utc": backup,
        "read_utc": reading,
        "snapshot_age_seconds": (reading - backup).total_seconds(),
        **result,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup_utc")
    args = parser.parse_args()
    try:
        result = report(
            os.environ["DATABASE_URL"], args.backup_utc, os.environ["RUNTIME_REPORT_KEY"]
        )
        encoded = json.dumps(result, default=datetime.isoformat, sort_keys=True, allow_nan=False)
    except (KeyError, ValueError, OverflowError, psycopg.Error):
        parser.error(
            "Check the snapshot, ledger consistency, report key and unfiltered read privileges."
        )
    print(encoded)


if __name__ == "__main__":
    main()
