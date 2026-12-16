"""Operator-only, installation-wide Prometheus snapshots from the runtime ledger."""

import argparse
import os
import re
from secrets import compare_digest
from threading import Lock

import psycopg
import uvicorn
from fastapi import FastAPI, Request, Response
from psycopg.rows import dict_row

# Aggregate events and attempts separately. Never multiply attempts by
# joining a run to its event stream before summing usage.
WORK = """WITH work AS (
    SELECT id, status, created_at, lease_until, CASE
        WHEN plan_id IS NOT NULL THEN 'task'
        WHEN workspace_image IS NOT NULL THEN 'workspace'
        ELSE mode END AS workload FROM runs
)"""
RUNS = (
    WORK
    + """, marks AS (
    SELECT run_id, min(created_at) FILTER(WHERE kind='run.claimed') AS claimed,
        max(created_at) FILTER(WHERE kind IN
          ('run.succeeded','run.failed','run.cancelled','approval.expired','approval.rejected')) AS ended,
        count(*) FILTER(WHERE kind='run.queued') AS admissions,
        count(*) FILTER(WHERE kind='limit.exceeded') AS limits,
        count(*) FILTER(WHERE kind='model.overload') AS overloads
    FROM events GROUP BY run_id
)
SELECT workload,
    count(*) AS runs,
    count(*) FILTER(WHERE status='queued') AS queued,
    count(*) FILTER(WHERE status='running') AS running,
    count(*) FILTER(WHERE status='running' AND lease_until<=now()) AS expired_leases,
    count(*) FILTER(WHERE status='awaiting_approval') AS waiting,
    count(*) FILTER(WHERE status='succeeded') AS succeeded,
    count(*) FILTER(WHERE status='cancelled') AS cancelled,
    count(*) FILTER(WHERE status='failed') AS failed,
    count(*) FILTER(WHERE admissions IS DISTINCT FROM 1 OR
        (status IN ('failed','succeeded','cancelled') AND ended IS NULL)) AS missing_records,
    count(claimed) AS first_claims,
    sum(extract(epoch FROM claimed-created_at)) AS first_claim_seconds,
    count(ended) AS terminal_events,
    sum(extract(epoch FROM ended-created_at)) AS completion_seconds,
    max(extract(epoch FROM now()-created_at)) FILTER
        (WHERE status='queued' AND claimed IS NULL) AS oldest_unclaimed_seconds,
    max(extract(epoch FROM now()-created_at)) FILTER
        (WHERE status IN ('queued','running','awaiting_approval')) AS oldest_open_seconds,
    sum(limits) AS limit_events,
    sum(overloads) AS overload_events
FROM work LEFT JOIN marks ON work.id=marks.run_id GROUP BY workload ORDER BY workload"""
)
ATTEMPTS = (
    WORK
    + """
SELECT workload,
    count(*) AS reservations,
    count(dispatch_at) AS dispatched,
    count(*) FILTER(WHERE dispatch_at IS NULL) AS unsent,
    count(*) FILTER(WHERE dispatch_at IS NOT NULL AND finished_at IS NULL) AS outstanding,
    max(extract(epoch FROM now()-dispatch_at)) FILTER
        (WHERE finished_at IS NULL) AS oldest_outstanding_seconds,
    count(*) FILTER(WHERE finished_at IS NOT NULL AND tokens IS NULL) AS unreported,
    count(tokens) AS reported,
    sum(tokens) AS reported_tokens,
    coalesce(sum(reserved) FILTER(WHERE tokens IS NULL),0) AS reserved_tokens,
    count(*) FILTER(WHERE invalid_detail) AS invalid_usage,
    count(finished_at) AS settlements,
    sum(extract(epoch FROM finished_at-dispatch_at)) AS settlement_seconds
FROM work JOIN model_attempts ON work.id=model_attempts.run_id
GROUP BY workload ORDER BY workload"""
)


# A permissive policy can coexist with a restrictive filter. A partial
# reading of the ledger must not look like an idle installation.
COVERAGE = """
WITH relevant AS (
    SELECT * FROM pg_policies WHERE schemaname='polyagent'
    AND tablename IN ('runs','events','guests','model_attempts')
    AND cmd IN ('SELECT','ALL')
)
SELECT
    count(*) FILTER(WHERE policyname='metrics_read' AND permissive='PERMISSIVE'
        AND 'polyagent_metrics'=ANY(roles) AND qual='true') = 4
    AND NOT EXISTS (
        SELECT FROM relevant WHERE permissive='RESTRICTIVE' AND
        ('public'=ANY(roles) OR EXISTS (
            SELECT FROM pg_roles WHERE rolname=ANY(roles) AND pg_has_role(oid,'USAGE'))))
    AND NOT row_security_active('polyagent.model_policies')
    AND NOT EXISTS (
        SELECT FROM pg_roles WHERE rolname IN (session_user,current_user)
            AND (rolsuper OR rolbypassrls OR rolcreaterole
            OR pg_has_role(oid,'polyagent_worker','MEMBER')
            OR pg_has_role(oid,'polyagent_api','MEMBER')
            OR pg_has_role(oid,'polyagent_approver','MEMBER')))
    AS covered
FROM relevant
"""


def snapshot(dsn):
    with psycopg.connect(dsn, connect_timeout=2, row_factory=dict_row) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        db.execute("SET LOCAL ROLE polyagent_metrics")
        db.execute("SET LOCAL search_path TO pg_catalog, polyagent, pg_temp")
        db.execute("SET LOCAL statement_timeout='2s'")
        if not db.execute(COVERAGE).fetchone()["covered"]:
            raise ValueError("incomplete monitoring grants")
        state = db.execute("""SELECT
               (SELECT coalesce(max(version),0) FROM model_policies) AS policy_version,
               (SELECT count(*) FROM guests WHERE released_at IS NULL) AS open_guests""").fetchone()
        rows = [state, *db.execute(RUNS).fetchall(), *db.execute(ATTEMPTS).fetchall()]
    series = {}
    for row in rows:
        workload = row.pop("workload", None)
        if workload not in {None, "agent", "demo", "local", "workspace", "task"}:
            raise ValueError("unknown workload")
        labels = "" if workload is None else f'{{workload="{workload}"}}'
        for key, value in row.items():
            if value is not None:
                series.setdefault("polyagent_" + key, []).append(f"{labels} {value}")
    return "".join(
        f"# TYPE {key} gauge\n" + "".join(f"{key}{sample}\n" for sample in samples)
        for key, samples in series.items()
    )


def create_app(dsn, key):
    if not dsn or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", key):
        raise ValueError("set DATABASE_URL and a separate RUNTIME_METRICS_KEY")
    expected = ("Bearer " + key).encode("ascii")
    app = FastAPI(openapi_url=None)
    busy = Lock()

    @app.get("/metrics")
    def scrape(request: Request):
        headers = request.headers.getlist("authorization")
        if len(headers) != 1 or not compare_digest(headers[0].encode("latin-1"), expected):
            return Response(status_code=401)
        if not busy.acquire(blocking=False):
            return Response(status_code=503)
        try:
            body = snapshot(dsn)
        except (psycopg.Error, ValueError):
            return Response(status_code=503)
        finally:
            busy.release()
        return Response(
            body,
            headers={
                "Cache-Control": "no-store",
                "Content-Type": "text/plain; version=0.0.4; charset=utf-8",
            },
        )

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=9918)
    args = parser.parse_args()
    uvicorn.run(
        create_app(os.getenv("DATABASE_URL", ""), os.getenv("RUNTIME_METRICS_KEY", "")),
        host="127.0.0.1",
        port=args.port,
        access_log=False,
        proxy_headers=False,
    )
