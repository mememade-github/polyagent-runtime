"""Summarize registered KVM slots, pauses and retained versions on a private backup."""

import argparse
import json
import os
from collections import Counter, defaultdict
from datetime import UTC, datetime
from statistics import quantiles

import psycopg
from psycopg.rows import dict_row

from .executor import IMAGE, _resources
from .latency import TERMINAL, distribution
from .storage import _digest

SLOTS = """
WITH starts AS (
    SELECT run_id,data->>'call_id' AS call_id,generation,created_at
    FROM events WHERE kind IN ('tool.started','hook.started') AND data ? 'input_sha256'
)
SELECT g.session_id,r.workspace_image AS image,g.registered_at,g.released_at,g.reading,
       s.created_at AS dispatched, g.generation=s.generation AS matched
FROM guests g FULL JOIN starts s USING(run_id,call_id)
LEFT JOIN runs r ON r.id=g.run_id
"""

PAUSES = """
WITH requests AS (
    SELECT run_id,data->>'id' AS id,created_at,
           lead(created_at) OVER (PARTITION BY run_id ORDER BY seq) AS next_request
    FROM events WHERE kind='pause.requested'
), confirmed AS (
    SELECT run_id,data->>'id' AS id,created_at,data->'revision' AS revision
    FROM events WHERE kind='run.paused'
), resumed AS (
    SELECT run_id,data->>'id' AS id,created_at FROM events WHERE kind='run.resumed'
)
SELECT p.run_id, r.status, q.created_at AS requested, q.next_request, p.confirmed_at,
       r.workspace_image IS NOT NULL AS workspace, c.revision, w.digest,
       (SELECT coalesce(sum(octet_length(convert_to(value,'UTF8'))),0)
        FROM jsonb_each_text(w.files)) AS checkpoint_bytes,
       c.created_at AS checkpoint,p.resumed_at,s.created_at AS resumed,
       (SELECT min(created_at) FROM events WHERE run_id=p.run_id AND kind='run.claimed'
        AND created_at>=p.resumed_at AND (q.next_request IS NULL OR created_at<q.next_request)) AS next_claim,
       (SELECT created_at FROM events WHERE run_id=p.run_id AND kind IN
         ('run.cancelled','approval.expired','approval.rejected','run.failed','run.succeeded')) AS ended
FROM pauses p FULL JOIN requests q USING(run_id,id)
FULL JOIN confirmed c USING(run_id,id) FULL JOIN resumed s USING(run_id,id)
LEFT JOIN runs r ON p.run_id=r.id
LEFT JOIN workspace_revisions w ON w.session_id=p.session_id
    AND w.version=(c.revision->>'version')::bigint
"""

VERSIONS = """
SELECT session_id,version,digest,files,created_at FROM workspace_revisions
ORDER BY session_id,version
"""


def counts(values):
    if not values:
        return {"n": 0}
    cuts = quantiles(values, n=100, method="inclusive") if len(values) > 1 else values * 99
    return {"n": len(values), "p50": cuts[49], "p95": cuts[94], "max": max(values)}


def peak(windows):
    changes = Counter()
    for start, end in windows:
        if start:
            changes[start] += 1
            if end:
                changes[end] -= 1
    current = maximum = 0
    for instant in sorted(changes):
        current += changes[instant]
        maximum = max(maximum, current)
    return maximum


def guests(rows, cutoff):
    windows = []
    statuses = Counter()
    measures = defaultdict(list)
    sessions = defaultdict(list)
    stopped = Counter()
    for row in rows:
        start, sent, end = row["registered_at"], row["dispatched"], row["released_at"]
        if (
            not row["matched"]
            or not IMAGE.fullmatch(row["image"] or "")
            or not sent
            or not (start or sent) <= sent <= (end or cutoff) <= cutoff
        ):
            raise ValueError("Invalid guest registration")
        windows.append((start, end))
        sample = row["reading"]
        if sample is None:
            statuses["missing" if end else "open"] += 1
            continue
        status = sample["status"]
        if (
            not end
            or (not start and status != "reclaimed")
            or status
            not in {
                "reclaimed",
                "unconfirmed",
                "invalid_receipt",
                "executor_timeout",
                "exited",
                "signalled",
                "timeout",
                "browser_error",
                "observed",
                "launch_error",
                "dependency_error",
                "artifact_error",
            }
        ):
            raise ValueError("Invalid release")
        statuses[status] += 1
        if status == "reclaimed":
            if sample["resources"] is not None:
                raise ValueError("Unobserved resources")
            continue
        elapsed = sample["exchange_ns"]
        if type(elapsed) is not int or not 0 <= elapsed < 2**63:
            raise ValueError("Invalid exchange")
        measures["exchange_ns"].append(elapsed)
        if (state := sample.get("launcher_exit")) is not None:
            if type(state["oom_killed"]) is not bool or type(state["exit_code"]) is not int:
                raise ValueError("Invalid exit")
            stopped["oom" if state["oom_killed"] else "other"] += 1
        if sample["resources"] is not None:
            meter = _resources(sample["resources"])
            if meter["boot_ns"] > elapsed:
                raise ValueError("Invalid elapsed time")
            for name, value in meter.items():
                if value is not None:
                    measures[name].append(value)
            sessions[row["session_id"]].append(meter["child_max_rss_kib"])
    return {
        "slots": len(windows),
        "outcomes": statuses,
        "launcher_exits": stopped,
        "missing_registration_times": sum(start is None for start, _ in windows),
        "peak_registered": peak(windows),
        "registration_ms": distribution(end - start for start, end in windows if start and end),
        "open_registration_age_ms": distribution(
            cutoff - start for start, end in windows if start and not end
        ),
        "unknown_resources": len(windows) - len(measures["child_cpu_us"]),
        "session_max_rss_kib": counts([max(values) for values in sessions.values()]),
        "samples": {
            name: counts(measures[name])
            for name in (
                "exchange_ns",
                "boot_ns",
                "child_cpu_us",
                "child_max_rss_kib",
                "staged_bytes",
                "memory_peak_bytes",
                "read_bytes",
                "written_bytes",
            )
        },
    }


def pauses(rows, cutoff):
    windows = []
    confirmations = []
    held = []
    claims = []
    pending = cancelled = unclaimed = 0
    for row in rows:
        request, start, finish, end = (
            row["requested"],
            row["confirmed_at"],
            row["resumed_at"],
            row["ended"],
        )
        checkpoint, resumed, claim = row["checkpoint"], row["resumed"], row["next_claim"]
        if (
            not row["run_id"]
            or not request
            or bool(start) != bool(checkpoint)
            or bool(finish) != bool(resumed)
            or bool(end) != (row["status"] in TERMINAL)
            or (finish and not start)
            or (row["next_request"] and (not finish or finish > row["next_request"]))
            or not request <= (end or cutoff) <= cutoff
            or (start and not request <= start <= checkpoint <= (resumed or end or cutoff))
            or (finish and not resumed <= finish <= (claim or end or cutoff) <= (end or cutoff))
        ):
            raise ValueError("Invalid pause")
        if not start:
            if end:
                cancelled += 1
            else:
                pending += 1
            continue
        if row["workspace"]:
            pin = row["revision"]
            if (
                not isinstance(pin, dict)
                or type(pin["version"]) is not int
                or pin["version"] < 0
                or pin["digest"] != (_digest({}) if not pin["version"] else row["digest"])
                or not pin["digest"]
            ):
                raise ValueError("Unknown checkpoint revision")
            if not finish and not end:
                held.append(row["checkpoint_bytes"])
        elif row["revision"] is not None:
            raise ValueError("Unexpected workspace")
        confirmations.append(start - request)
        windows.append((start, finish or end))
        if claim:
            claims.append(claim - finish)
        elif finish:
            unclaimed += 1
    return {
        "confirmed": len(windows),
        "pending": pending,
        "ended_before_pause": cancelled,
        "peak_paused": peak(windows),
        "open_workspace_pauses": len(held),
        "open_checkpoint_bytes": sum(held),
        "confirmation_ms": distribution(confirmations),
        "completed_pause_ms": distribution(end - start for start, end in windows if end),
        "open_pause_age_ms": distribution(cutoff - start for start, end in windows if not end),
        "resume_to_claim_ms": distribution(claims),
        "resumed_without_claim": unclaimed,
    }


def versions(rows, cutoff):
    ages = []
    sizes = []
    removed = added = modified = before_bytes = after_bytes = 0
    sessions = 0
    current = None
    for row in rows:
        if row["session_id"] != current:
            sessions += 1
            current = row["session_id"]
            previous = {}
            version = 0
        version += 1
        files = row["files"]
        if (
            row["version"] != version
            or not isinstance(files, dict)
            or not all(isinstance(value, str) for value in files.values())
            or _digest(files) != row["digest"]
        ):
            raise ValueError("Invalid workspace revision")
        ages.append(cutoff - row["created_at"])
        sizes.append(sum(len(text.encode()) for text in files.values()))
        for path in files.keys() | previous.keys():
            if previous.get(path) == files.get(path):
                continue
            if path not in files:
                removed += 1
            elif path not in previous:
                added += 1
            else:
                modified += 1
            before_bytes += len(previous.get(path, "").encode())
            after_bytes += len(files.get(path, "").encode())
        previous = files
    return {
        "sessions": sessions,
        "retained_bytes": sum(sizes),
        "version_bytes": counts(sizes),
        "age_ms": distribution(ages),
        "added": added,
        "modified": modified,
        "removed": removed,
        "changed_before_bytes": before_bytes,
        "changed_after_bytes": after_bytes,
    }


def report(dsn, backup_utc):
    cutoff = datetime.fromisoformat(backup_utc)
    with psycopg.connect(dsn, row_factory=dict_row) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        db.execute("SET LOCAL row_security=off")
        db.execute("SET LOCAL search_path TO pg_catalog,polyagent,pg_temp")
        db.execute("SET LOCAL TIME ZONE 'UTC'")
        reading = db.execute("SELECT now() AS reading").fetchone()["reading"]
        if cutoff.tzinfo != UTC or cutoff > reading:
            raise ValueError("Invalid snapshot time")
        result = {
            "backup_utc": cutoff.isoformat(),
            "snapshot_age_seconds": (reading - cutoff).total_seconds(),
        }
        for name, sql, group in (
            ("guests", SLOTS, guests),
            ("pauses", PAUSES, pauses),
            ("versions", VERSIONS, versions),
        ):
            with db.cursor(name="capacity") as rows:
                rows.execute(sql)
                result[name] = group(rows, cutoff)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("backup_utc")
    args = parser.parse_args()
    try:
        result = report(os.environ["DATABASE_URL"], args.backup_utc)
        print(json.dumps(result, sort_keys=True, allow_nan=False))
    except (KeyError, TypeError, AttributeError, OverflowError, ValueError, psycopg.Error):
        parser.error("Check the snapshot, ledger consistency and unfiltered read privileges.")


if __name__ == "__main__":
    main()
