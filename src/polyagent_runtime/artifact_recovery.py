"""Reconcile stored files with their event references on an isolated restored database."""

import json
import os
import sys

import psycopg
from psycopg.rows import dict_row

# Plain builds record only size and digest. Only retained transfers have a file reference.
FILES = """
WITH receipts AS (
    SELECT id, tenant_id, user_id, session_id, run_id,
           data #> '{result,command,artifact}' AS ref
    FROM events
    WHERE kind = 'tool.completed'
      AND data #> '{result,command,artifact}' ?| ARRAY['id','name','format']
), checked AS (
    SELECT CASE
        WHEN a.id IS NULL THEN 'missing'
        WHEN e.id IS NULL THEN 'orphaned'
        WHEN (a.tenant_id,a.user_id,a.session_id,a.run_id,a.ref)
             IS DISTINCT FROM (e.tenant_id,e.user_id,e.session_id,e.run_id,e.ref)
          OR a.ref->>'id' IS DISTINCT FROM a.id
          OR a.ref->'bytes' IS DISTINCT FROM to_jsonb(a.size)
          OR (a.body IS NULL) <> (a.retired_at IS NOT NULL)
          OR (a.body IS NOT NULL AND (
                octet_length(a.body) <> a.size
                OR encode(sha256(a.body),'hex') IS DISTINCT FROM a.ref->>'sha256'))
        THEN 'mismatched'
        WHEN a.retired_at IS NOT NULL THEN 'retired'
        WHEN a.expires_at <= now() THEN 'awaiting_cleanup'
        ELSE 'retained'
    END AS state
    FROM receipts e FULL JOIN artifacts a ON e.id = a.event_id
)
SELECT count(*) FILTER (WHERE state='missing') AS missing,
       count(*) FILTER (WHERE state='orphaned') AS orphaned,
       count(*) FILTER (WHERE state='mismatched') AS mismatched,
       count(*) FILTER (WHERE state='retired') AS retired,
       count(*) FILTER (WHERE state='awaiting_cleanup') AS awaiting_cleanup,
       count(*) FILTER (WHERE state='retained') AS retained,
       (SELECT count(*) FROM artifact_grants g JOIN artifacts a ON a.id=g.artifact_id
        WHERE g.revoked_at IS NULL AND a.retired_at IS NULL
          AND least(g.expires_at,a.expires_at)>now()) AS unexpired_grants
FROM checked
"""


def report(dsn):
    with psycopg.connect(dsn, row_factory=dict_row) as db:
        db.execute("SET TRANSACTION READ ONLY")
        db.execute("SET LOCAL row_security=off")
        db.execute("SET LOCAL search_path TO pg_catalog,polyagent,pg_temp")
        return db.execute(FILES).fetchone()


def main():
    try:
        result = report(os.environ["DATABASE_URL"])
    except (KeyError, psycopg.Error):
        print("Check the restored schema and unfiltered read privileges.", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return int(any(result[key] for key in ("missing", "orphaned", "mismatched")))


if __name__ == "__main__":
    sys.exit(main())
