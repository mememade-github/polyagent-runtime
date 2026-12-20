"""Reprice one UTC month on an isolated, installation-wide ledger snapshot."""

import argparse
import json
import os
from datetime import UTC, datetime
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal

import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field

from .api import unique_fields

Amount = Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,11})(\.[0-9]{1,9})?$")]
Pool = Annotated[str, Field(pattern="^[a-z][a-z0-9_-]{0,47}$")]
Digest = Annotated[str, Field(pattern="^[a-f0-9]{64}$")]
Seconds = Annotated[int, Field(ge=0)]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Tokens(Record):
    input_per_million: Amount
    cached_per_million: Amount
    output_per_million: Amount


class Hosted(Record):
    pool: Pool


class Prices(Record):
    quarter: str
    currency: str = Field(pattern="^[A-Z]{3}$")
    deployments: dict[Digest, Tokens | Hosted]
    gpu_hour: dict[Pool, Amount]
    slot_hour: dict[Literal["executor", "browser"], Amount]
    observation_month: Amount | None


class Meter(Record):
    busy_gpu_seconds: Seconds
    idle_gpu_seconds: Seconds


class Charge(Record):
    run_id: str = Field(pattern="^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$")
    ordinal: int = Field(gt=0)
    amount: str = Field(pattern=r"^(0|[1-9][0-9]{0,17})(\.[0-9]{1,15})?$")


class Statement(Record):
    month: str = Field(pattern=r"^[1-9][0-9]{3}-(0[1-9]|1[012])$")
    backup_utc: str = Field(
        pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z$"
    )
    prices: Prices
    meters: dict[Pool, Meter]
    completed: list[str] | None
    invoice: list[Charge] | None


ATTEMPTS = """
SELECT m.run_id, m.ordinal, m.reserved, m.started_at, m.dispatch_at, m.finished_at,
       m.tokens, m.prompt_tokens, m.completion_tokens, m.cached_tokens, m.invalid_detail,
       m.response_id_sha256,
       p.data->>'deployment' AS deployment, coalesce(f.data->>'error'='deployment_mismatch',false) AS mismatch,
       r.status AS run_status
  FROM model_attempts m JOIN runs r ON r.id=m.run_id
  LEFT JOIN events p ON p.run_id=m.run_id AND p.seq=m.policy_seq
       AND p.kind='policy.model' AND p.generation=m.generation AND p.data->>'decision'='allowed'
  LEFT JOIN events f ON f.run_id=m.run_id AND f.kind='run.failed'
 WHERE coalesce(m.dispatch_at,m.started_at)>=%s AND coalesce(m.dispatch_at,m.started_at)<%s
 ORDER BY m.run_id,m.ordinal"""

SLOTS = """
SELECT g.run_id, g.call_id, g.released_at, s.created_at AS start,
       CASE WHEN s.kind='hook.started' THEN 'patch_hook' ELSE q.data->'call'->>'name' END AS tool
  FROM guests g
  LEFT JOIN events s ON s.run_id=g.run_id AND s.generation=g.generation
      AND s.kind IN ('tool.started','hook.started') AND s.data->>'call_id'=g.call_id
  LEFT JOIN events q ON q.run_id=g.run_id AND q.kind IN ('approval.requested','approval.revised')
      AND q.data->>'id'=s.data->>'approval_id'
 WHERE (s.created_at IS NULL OR s.created_at<%s) AND (g.released_at IS NULL OR g.released_at>%s)
 ORDER BY g.run_id,g.call_id"""

UNMATCHED = """
SELECT e.run_id, e.seq, e.kind FROM events e
WHERE e.created_at>=%s AND e.created_at<%s AND (
  (e.kind='policy.model' AND e.data->>'decision'='allowed' AND NOT EXISTS (
     SELECT FROM model_attempts m WHERE m.run_id=e.run_id AND m.generation=e.generation
       AND m.policy_seq=e.seq AND m.dispatch_at IS NOT NULL))
  OR ((e.kind='hook.started' OR (e.kind='tool.started' AND e.data ? 'input_sha256'))
      AND NOT EXISTS (SELECT FROM guests g WHERE g.run_id=e.run_id
        AND g.generation=e.generation AND g.call_id=e.data->>'call_id'))
  OR (e.kind IN ('run.failed','approval.requested','run.succeeded','input.requested')
      AND e.data->>'usage' IS NOT NULL AND NOT EXISTS (
        SELECT FROM model_attempts m WHERE m.run_id=e.run_id AND m.dispatch_at IS NOT NULL)))
ORDER BY e.run_id,e.seq"""

SUCCESSES = """
SELECT r.id, r.mode, r.plan_id IS NULL AND NOT (s.data ? 'draft') AND r.mode<>'demo' AS eligible,
       EXISTS (SELECT 1 FROM model_attempts m WHERE m.run_id=r.id AND m.dispatch_at IS NOT NULL)
           AS metered
  FROM runs r JOIN events s ON s.run_id=r.id AND s.kind='run.succeeded'
 WHERE s.created_at>=%s AND s.created_at<%s AND r.status='succeeded'"""


def display(amount):
    # Round only at the output boundary. Even one microsecond at an hourly
    # rate and a fractional token price share an exact rational subtotal.
    if amount is None:
        return None
    whole, digits = divmod(round(amount * 10**18), 10**18)
    return f"{whole}.{digits:018}".rstrip("0").rstrip(".")


def model(row, price):
    if not row["dispatch_at"]:
        return "unsent", None
    if row["mismatch"]:
        return "deployment_mismatch", None
    if not row["finished_at"]:
        return "outstanding", None
    if not row["deployment"]:
        return "missing_deployment", None
    if price is None:
        return "missing_price", None
    prompt, output, cached = (
        row[k] for k in ("prompt_tokens", "completion_tokens", "cached_tokens")
    )
    if row["invalid_detail"] or (prompt is not None and cached is not None and cached > prompt):
        return "invalid_usage", None
    if None in (row["tokens"], prompt, output):
        return "missing_usage", None
    if prompt + output != row["tokens"]:
        return "invalid_usage", None
    if isinstance(price, Hosted):
        return "pool", None
    regular = Fraction(price.input_per_million)
    discount = Fraction(price.cached_per_million)
    if cached is None and prompt and regular != discount:
        return "missing_cache", None
    cost = prompt * regular + (cached or 0) * (discount - regular)
    return "tokens", (cost + output * Fraction(price.output_per_million)) / 1_000_000


def slots(db, start, end, rates):
    seen = set()
    for row in db.execute(SLOTS, (end, start)):
        identity = row["run_id"], row["call_id"]
        release, begin = row["released_at"], row["start"]
        if not begin or identity in seen or (release and release < begin):
            raise ValueError("Inconsistent guest ledger")
        seen.add(identity)
        if row["tool"] in (
            "workspace_collect",
            "workspace_upload",
            "workspace_browser",
            "workspace_interact",
        ):
            kind = "browser"
        elif row["tool"] in ("patch_hook", "run_command", "open_terminal"):
            kind = "executor"
        else:
            raise ValueError("Unknown guest type")
        duration = min(release or end, end) - max(begin, start)
        micros = (duration.days * 86400 + duration.seconds) * 1_000_000 + duration.microseconds
        rate = rates.get(kind)
        amount = Fraction(rate) * micros / 3_600_000_000 if rate is not None and release else None
        yield (
            {
                "run_id": identity[0],
                "call_id": identity[1],
                "kind": kind,
                "start": begin,
                "release": release,
                "slot_microseconds": micros,
                "amount": display(amount),
            },
            amount,
        )


def calculate(db, statement, start, end):
    prices = statement.prices
    successes = db.execute(SUCCESSES, (start, end)).fetchall()
    eligible = {r["id"] for r in successes if r["eligible"]}
    completed = statement.completed or []
    if len(set(completed)) != len(completed) or not set(completed) <= eligible:
        raise ValueError("Ineligible completion")
    unmetered = [r["id"] for r in successes if r["mode"] != "demo" and not r["metered"]]
    issues = []
    attempts, guests, pools = [], [], {}
    known = Fraction(0)
    unmatched = db.execute(UNMATCHED, (start, end)).fetchall()
    if unmatched:
        issues.append("missing_ledger_rows")
    if unmetered:
        issues.append("unmetered_success")
    if prices.observation_month is None:
        issues.append("missing_observation")
    else:
        known += Fraction(prices.observation_month)

    configured = {p.pool for p in prices.deployments.values() if isinstance(p, Hosted)}
    for name in sorted(configured | prices.gpu_hour.keys() | statement.meters.keys()):
        meter = statement.meters.get(name)
        rate = prices.gpu_hour.get(name)
        pools[name] = {"meter": meter.model_dump() if meter else None, "amount": None}
        if meter is None or rate is None:
            issues.append("missing_gpu_meter" if meter is None else "missing_gpu_price")
            continue
        amount = Fraction(rate) * (meter.busy_gpu_seconds + meter.idle_gpu_seconds) / 3600
        known += amount
        pools[name]["amount"] = display(amount)

    charges = {}
    for item in statement.invoice or []:
        key = (item.run_id, item.ordinal)
        if key in charges:
            raise ValueError("Duplicate charge")
        charges[key] = Fraction(item.amount)
    for row in db.execute(ATTEMPTS, (start, end)):
        for key in ("tokens", "prompt_tokens", "completion_tokens", "cached_tokens"):
            if row[key] is not None:
                row[key] = int(row[key])
        price = prices.deployments.get(row["deployment"])
        state, amount = model(row, price)
        if amount is not None:
            known += amount
        elif state not in ("pool", "unsent"):
            issues.append(state)
        reference = charges.pop((row["run_id"], row["ordinal"]), None)
        check = None
        if statement.invoice is not None:
            if reference is None:
                if amount is not None:
                    check = "absent"
            elif amount is None:
                check = "unexpected" if state in ("pool", "unsent") else "unresolved"
            else:
                check = "matched" if reference == amount else "different"
            if check and check != "matched":
                issues.append("invoice_" + check)
        attempts.append(
            {
                **row,
                "state": state,
                "amount": display(amount),
                "pool": price.pool if isinstance(price, Hosted) else None,
                "invoice_amount": display(reference),
                "comparison": check,
            }
        )
    if charges:
        issues.append("extra_charges")

    for guest, amount in slots(db, start, end, prices.slot_hour):
        guests.append(guest)
        if amount is None:
            issues.append("missing_slot_price" if guest["release"] else "unreleased")
        else:
            known += amount
    return {
        "month": statement.month,
        "backup_utc": statement.backup_utc,
        "prices": prices.model_dump(),
        "attempts": attempts,
        "slots": guests,
        "pools": pools,
        "extra_charges": [
            {"run_id": k[0], "ordinal": k[1], "amount": display(v)} for k, v in charges.items()
        ],
        "invoice_supplied": statement.invoice is not None,
        "unmatched_events": unmatched,
        "unmetered_successes": sorted(unmetered),
        "issues": sorted(set(issues)),
        "known_subtotal": display(known),
        "monthly_estimate": None if issues else display(known),
        "completed": None if statement.completed is None else len(completed),
        "per_completion": display(known / len(completed)) if completed and not issues else None,
    }


def report(dsn, raw):
    statement = Statement.model_validate(json.loads(raw.decode(), object_pairs_hook=unique_fields))
    start = datetime.strptime(statement.month, "%Y-%m").replace(tzinfo=UTC)
    end = datetime(start.year + start.month // 12, start.month % 12 + 1, 1, tzinfo=UTC)
    if statement.prices.quarter != f"{start.year}-Q{(start.month - 1) // 3 + 1}":
        raise ValueError("Wrong quarter")
    backup = datetime.fromisoformat(statement.backup_utc)
    with psycopg.connect(dsn, row_factory=dict_row) as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        db.execute("SET LOCAL row_security=off")
        db.execute("SET LOCAL search_path TO pg_catalog,polyagent,pg_temp")
        db.execute("SET LOCAL TIME ZONE 'UTC'")
        bounds = db.execute("""SELECT now() AS reading, greatest(
          (SELECT max(created_at) FROM events),
          (SELECT max(greatest(started_at,dispatch_at,finished_at)) FROM model_attempts),
          (SELECT max(released_at) FROM guests)) AS latest""").fetchone()
        if not end <= backup <= bounds["reading"] or (
            bounds["latest"] and bounds["latest"] > backup
        ):
            raise ValueError("Inconsistent snapshot")
        result = calculate(db, statement, start, end)
    result["statement_sha256"] = sha256(raw).hexdigest()
    result["prices_sha256"] = sha256(
        json.dumps(result["prices"], sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("statement", type=Path)
    args = parser.parse_args()
    try:
        output = report(os.environ["DATABASE_URL"], args.statement.read_bytes())
        encoded = json.dumps(output, default=datetime.isoformat, sort_keys=True)
    except (KeyError, ValueError, OverflowError, RecursionError, OSError, psycopg.Error):
        parser.error(
            "Cannot reconcile statement. Check input, snapshot time, ledger and read privileges."
        )
    print(encoded)
    if output["issues"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
