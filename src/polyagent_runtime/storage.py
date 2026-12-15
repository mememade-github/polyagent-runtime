"""One PostgreSQL transaction per operation. Only read_document is replayable."""

import json
import re
from contextlib import contextmanager
from hashlib import sha256
from importlib.resources import files

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

Owner = tuple[str, str]
DOCUMENT = re.compile(r"/memories/[a-zA-Z0-9_-]{1,64}\.txt")
MAX_TOOL_CALLS = 8
MODES = ("demo", "local", "agent")
SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-|gh[pousr]_|github_pat_)[\w-]{20,}|"
    r"""\b(?:api[_-]?key|access[_-]?token|password)["']?\s*[:=]\s*\S+|\bBearer\s+\S+""",
    re.IGNORECASE,
)


class StorageError(ValueError):
    """Safe to expose as an API error code."""


def _require(condition, code="invalid"):
    if not condition:
        raise StorageError(code)


def _text(value):
    return isinstance(value, str) and value.strip() and "\x00" not in value


def _path(path):
    _require(isinstance(path, str) and DOCUMENT.fullmatch(path))


def _duration(value):
    _require(type(value) is int and 0 < value <= 2**31 - 1)


def _usage(value, partial):
    _require(value is None or (type(value) is int and value >= 0))
    _require(type(partial) is bool and (not partial or value is not None))
    return {"usage": value, "usage_partial": True} if partial else {"usage": value}


def _digest(value):
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode()).hexdigest()


def _scope(db, owner):
    tenant, user = owner
    _require(_text(tenant) and _text(user))
    db.execute(
        "SELECT set_config('app.tenant_id', %s, true), set_config('app.user_id', %s, true)",
        owner,
    )


def _run(db, run_id):
    row = db.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone()
    _require(row, "not_found")
    return row


def _owns_lease(db, run, generation):
    # Check the database clock *after* acquiring the row lock.
    _require(type(generation) is int)
    _require(run["status"] == "running" and run["generation"] == generation, "conflict")
    valid = db.execute("SELECT clock_timestamp() < %s AS valid", (run["lease_until"],))
    _require(valid.fetchone()["valid"], "conflict")


def _document(db, path, *, body=False):
    _path(path)
    columns = sql.SQL("version, content" if body else "version")
    row = db.execute(
        sql.SQL("SELECT {} FROM memories WHERE path=%s ORDER BY version DESC LIMIT 1").format(
            columns
        ),
        (path,),
    ).fetchone()
    _require(row, "not_found")
    return row


def _event(db, run, kind):
    event = db.execute(
        "SELECT data FROM events WHERE run_id=%s AND kind=%s", (run["id"], kind)
    ).fetchone()
    return event["data"] if event else None


def _binding(run, call):
    return _digest([run["tenant_id"], run["user_id"], run["session_id"], run["id"], call])


def _approval(db, run):
    request = db.execute(
        """SELECT data FROM events WHERE run_id=%s AND kind='approval.requested'
           ORDER BY seq DESC LIMIT 1""",
        (run["id"],),
    ).fetchone()
    if not request:
        return None
    data = request["data"]
    row = db.execute(
        "SELECT id, digest, expires_at FROM approvals WHERE run_id=%s AND id=%s",
        (run["id"], data["id"]),
    ).fetchone()
    _require(row and row["digest"] == data["digest"] == _binding(run, data["call"]), "conflict")
    return {
        **row,
        "call": data["call"],
        "step": data.get("step", 1),
        "effect": "read",
        "expires_at": row["expires_at"].isoformat(),
    }


def _receipt(db, run, approval):
    event = db.execute(
        """SELECT data FROM events WHERE run_id=%s AND kind='tool.completed'
           AND data->>'approval_id'=%s""",
        (run["id"], approval["id"]),
    ).fetchone()
    if not event:
        return None
    receipt = event["data"]
    _require(
        receipt["digest"] == approval["digest"] and receipt["call_id"] == approval["call"]["id"],
        "conflict",
    )
    return receipt


def _completed(db, run, *, excluding=None):
    """Validate the chain before using a receipt for either context or task evidence."""
    rows = db.execute(
        """SELECT q.data AS proposal, g.data AS grant_data, t.data AS receipt
           FROM events q JOIN approvals a ON a.id=q.data->>'id' AND a.run_id=q.run_id
             AND a.digest=q.data->>'digest'
           JOIN events g ON g.run_id=q.run_id AND g.kind='approval.granted'
             AND g.data->>'id'=q.data->>'id' AND g.seq>q.seq
           JOIN events t ON t.run_id=q.run_id AND t.kind='tool.completed'
             AND t.data->>'approval_id'=q.data->>'id' AND t.seq>g.seq
           WHERE q.run_id=%s AND q.kind='approval.requested'
             AND q.data->>'id' IS DISTINCT FROM %s
           ORDER BY q.seq""",
        (run["id"], excluding),
    ).fetchall()
    completed = []
    for step, row in enumerate(rows, 1):
        request, receipt = row["proposal"], row["receipt"]
        call = request["call"]
        _require(
            step == request.get("step", 1)
            and receipt["call_id"] == call["id"]
            and receipt["result"]["version"] == call["version"]
            and receipt["digest"]
            == row["grant_data"]["digest"]
            == request["digest"]
            == _binding(run, call),
            "conflict",
        )
        completed.append((call, receipt))
    return completed


def _previous(db, run, approval):
    if not approval or approval["step"] == 1:
        return []
    rows = _completed(db, run, excluding=approval["id"])
    _require(len(rows) == approval["step"] - 1, "conflict")
    return [(call, receipt["result"]["content"]) for call, receipt in rows]


def _read_evidence(db, run):
    required = _event(db, run, "run.queued").get("required_reads", [])
    completed = []
    for call, receipt in _completed(db, run):
        if call["name"] == "read_document":
            completed.append(
                {
                    "path": call["path"],
                    "version": call["version"],
                    "call_id": call["id"],
                    "approval_id": receipt["approval_id"],
                }
            )
    seen = {(item["path"], item["version"]) for item in completed}
    missing = [item for item in required if (item["path"], item["version"]) not in seen]
    return {"completed": completed, "required": required, "missing": missing}


def _expired(db, approval):
    return db.execute(
        "SELECT clock_timestamp() >= expires_at AS expired FROM approvals WHERE id=%s",
        (approval["id"],),
    ).fetchone()["expired"]


def _approved(db, run):
    approval = _approval(db, run)
    if approval:
        granted = db.execute(
            """SELECT data->>'id' AS id, data->>'digest' AS digest FROM events
               WHERE run_id=%s AND kind='approval.granted' AND data->>'id'=%s""",
            (run["id"], approval["id"]),
        ).fetchone()
        _require(
            granted and (granted["id"], granted["digest"]) == (approval["id"], approval["digest"]),
            "conflict",
        )
    return approval


def _release(db, run, status):
    db.execute(
        "UPDATE runs SET status=%s, worker=NULL, lease_until=NULL WHERE id=%s",
        (status, run["id"]),
    )


class Store:
    def __init__(self, dsn: str, *, policy: str = "read-v1"):
        _require(_text(policy))
        self.dsn = dsn
        self.policy = policy

    def migrate(self) -> None:
        with psycopg.connect(self.dsn) as db:
            db.execute("SELECT pg_advisory_xact_lock(hashtext('polyagent.schema'))")
            db.execute(files(__package__).joinpath("schema.sql").read_text(encoding="utf-8"))

    @contextmanager
    def _transaction(self, role, owner=None):
        with psycopg.connect(self.dsn, row_factory=dict_row) as db:
            db.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier("polyagent_" + role)))
            db.execute("SET LOCAL search_path TO pg_catalog, polyagent, pg_temp")
            if owner is not None:
                _scope(db, owner)
            yield db

    def check(self, *, worker: bool = False, api: bool = True) -> None:
        """Check the roles a command uses: the API's two, the worker's, or all three."""
        roles = (("api", "approver") if api else ()) + (("worker",) if worker else ())
        for role in roles:
            with self._transaction(role) as db:
                db.execute(
                    "SELECT s.seq, r.status, e.schema_version, a.digest, m.version "
                    "FROM sessions s, runs r, events e, approvals a, memories m LIMIT 0"
                )
                grants = db.execute(
                    """SELECT to_regclass('polyagent.requested_step') IS NOT NULL
                          AND has_table_privilege('events', 'INSERT')
                          AND has_column_privilege('sessions','seq','UPDATE')
                          AND has_column_privilege('runs','status','UPDATE')
                          AND CASE current_user
                              WHEN 'polyagent_api' THEN has_table_privilege('sessions','INSERT')
                                  AND has_table_privilege('runs','INSERT')
                                  AND has_table_privilege('memories','INSERT')
                              WHEN 'polyagent_worker' THEN has_table_privilege('approvals','INSERT')
                                  AND has_column_privilege('runs','generation','UPDATE')
                                  AND has_column_privilege('runs','approval_until','UPDATE')
                              ELSE true
                          END AS ready"""
                ).fetchone()
                _require(grants["ready"], "conflict")

    def create_session(self, owner: Owner) -> str:
        with self._transaction("api", owner) as db:
            return db.execute(
                "INSERT INTO sessions(tenant_id, user_id) VALUES (%s,%s) RETURNING id", owner
            ).fetchone()["id"]

    def put_memory(self, owner: Owner, path: str, content: str, version: int) -> int:
        _path(path)
        _require(type(version) is int and 0 <= version < 2**63 - 1)
        _require(isinstance(content, str) and len(content) <= 8192 and "\x00" not in content)
        _require(not SECRET.search(content))
        with self._transaction("api", owner) as db:
            # Concurrent writers can observe the same max; only one can insert its successor.
            row = db.execute(
                """INSERT INTO memories
                       (tenant_id, user_id, path, content, content_hash, policy_version, version)
                   SELECT %s,%s,%s,%s,%s,%s,coalesce(max(version),0)+1
                   FROM memories WHERE path=%s HAVING coalesce(max(version),0)=%s
                   ON CONFLICT DO NOTHING RETURNING version""",
                (
                    *owner,
                    path,
                    content,
                    sha256(content.encode()).hexdigest(),
                    self.policy,
                    path,
                    version,
                ),
            ).fetchone()
            _require(row, "conflict")
            return row["version"]

    def read_memory(self, owner: Owner, path: str) -> dict:
        with self._transaction("api", owner) as db:
            return _document(db, path, body=True)

    def _append(self, db, run, kind, data):
        # Compare the session cursor with the actual log, even on the first
        # event of a new run. A failed insert also rolls back this increment.
        row = db.execute(
            """UPDATE sessions s SET seq=seq+1 WHERE id=%s AND seq=(
                   SELECT coalesce(max(e.seq),0) FROM events e WHERE e.session_id=s.id
               ) RETURNING seq""",
            (run["session_id"],),
        ).fetchone()
        _require(row, "conflict")
        db.execute(
            """INSERT INTO events
                   (session_id, tenant_id, user_id, run_id, seq, generation, actor,
                    policy_version, kind, data)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                run["session_id"],
                run["tenant_id"],
                run["user_id"],
                run["id"],
                row["seq"],
                run["generation"],
                run["worker"] or run["user_id"],
                self.policy,
                kind,
                Jsonb(data),
            ),
        )

    def enqueue(
        self,
        owner: Owner,
        session_id: str,
        key: str,
        prompt: str,
        mode: str,
        *,
        max_tool_calls: int = 1,
        required_reads: list[dict] | None = None,
    ) -> str:
        _require(_text(key) and len(key) <= 256 and _text(prompt) and mode in MODES)
        request = {"prompt": prompt, "mode": mode}
        _require(type(max_tool_calls) is int and 1 <= max_tool_calls <= MAX_TOOL_CALLS)
        if max_tool_calls != 1:
            _require(mode == "agent")
            request["max_tool_calls"] = max_tool_calls
        if required_reads is not None:
            _require(isinstance(required_reads, list) and len(required_reads) <= max_tool_calls)
            if required_reads:
                _require(mode in ("demo", "agent"))
                for item in required_reads:
                    _require(isinstance(item, dict) and item.keys() == {"path", "version"})
                    _path(item["path"])
                    _duration(item["version"])
                unique = {(item["path"], item["version"]) for item in required_reads}
                _require(len(unique) == len(required_reads))
                request["required_reads"] = required_reads
        digest = _digest(request)
        with self._transaction("api", owner) as db:
            session = db.execute(
                "SELECT id FROM sessions WHERE id=%s FOR UPDATE", (session_id,)
            ).fetchone()
            _require(session, "not_found")
            existing = db.execute(
                "SELECT id, request_digest FROM runs WHERE session_id=%s AND request_key=%s",
                (session_id, key),
            ).fetchone()
            if existing:
                _require(existing["request_digest"] == digest, "conflict")
                return existing["id"]
            busy = db.execute(
                """SELECT id FROM runs WHERE session_id=%s
                   AND status IN ('queued','running','awaiting_approval')""",
                (session_id,),
            ).fetchone()
            _require(not busy, "conflict")
            run = db.execute(
                """INSERT INTO runs(session_id, tenant_id, user_id, request_key, request_digest, mode)
                   VALUES (%s,%s,%s,%s,%s,%s) RETURNING *""",
                (session_id, *owner, key, digest, mode),
            ).fetchone()
            self._append(db, run, "run.queued", request)
            return run["id"]

    def get_run(self, owner: Owner, run_id: str) -> dict:
        with self._transaction("api", owner) as db:
            run = _run(db, run_id)
            success = _event(db, run, "run.succeeded")
            failure = _event(db, run, "run.failed")
            return {
                "id": run_id,
                "session_id": run["session_id"],
                "status": run["status"],
                "result": success and success["result"],
                "error": failure and failure["error"],
                "reads": _read_evidence(db, run),
                "approval": _approval(db, run) if run["status"] == "awaiting_approval" else None,
            }

    def events(self, owner: Owner, run_id: str, after: int = 0) -> list[dict]:
        _require(type(after) is int and 0 <= after < 2**63)
        with self._transaction("api", owner) as db:
            _run(db, run_id)
            return db.execute(
                """SELECT id, session_id, run_id, seq, kind, data, actor, generation,
                          policy_version, schema_version, created_at::text AS created_at
                   FROM events WHERE run_id=%s AND seq>%s ORDER BY seq""",
                (run_id, after),
            ).fetchall()

    def history(self, owner: Owner, session_id: str, mode: str) -> list[dict]:
        _require(mode in MODES)
        with self._transaction("worker", owner) as db:
            session = db.execute("SELECT id FROM sessions WHERE id=%s", (session_id,)).fetchone()
            _require(session, "not_found")
            pairs = db.execute(
                """SELECT q.data->>'prompt' AS prompt, s.data->>'result' AS result
                   FROM events q JOIN events s USING(run_id)
                   WHERE q.session_id=%s AND q.kind='run.queued' AND q.data->>'mode'=%s
                     AND s.kind='run.succeeded'
                   ORDER BY s.seq DESC LIMIT 3""",
                (session_id, mode),
            ).fetchall()
            messages = []
            for pair in reversed(pairs):
                messages.append({"role": "user", "content": pair["prompt"]})
                messages.append({"role": "assistant", "content": pair["result"]})
            return messages

    def cancel(self, owner: Owner, run_id: str) -> None:
        with self._transaction("api", owner) as db:
            run = _run(db, run_id)
            _require(run["status"] in ("queued", "running", "awaiting_approval"), "conflict")
            _release(db, run, "cancelled")
            self._append(db, {**run, "worker": None}, "run.cancelled", {})

    def expire_one(self, worker: str, mode: str) -> bool:
        """Sweep one waiting run. Never compete for ownership of a granted job."""
        _require(_text(worker) and mode in MODES)
        with self._transaction("worker") as db:
            run = db.execute(
                """SELECT * FROM runs WHERE status='awaiting_approval' AND mode=%s
                   AND approval_until <= statement_timestamp()
                   ORDER BY approval_until FOR UPDATE SKIP LOCKED LIMIT 1""",
                (mode,),
            ).fetchone()
            if not run:
                return False
            _scope(db, (run["tenant_id"], run["user_id"]))
            approval = _approval(db, run)
            _require(approval and _expired(db, approval), "conflict")
            self._append(
                db,
                {**run, "worker": worker},
                "approval.expired",
                {"id": approval["id"], "digest": approval["digest"], "basis": "deadline"},
            )
            _release(db, run, "cancelled")
            return True

    def claim(self, worker: str, lease_seconds: int, mode: str) -> dict | None:
        """Claim only runs submitted in this worker's mode. Others stay queued."""
        _duration(lease_seconds)
        _require(_text(worker) and mode in MODES)
        with self._transaction("worker") as db:
            run = db.execute(
                """WITH picked AS (
                        SELECT id FROM runs WHERE mode=%s AND (status='queued'
                           OR (status='running' AND lease_until <= clock_timestamp()))
                        ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1
                   )
                   UPDATE runs SET status='running', worker=%s, generation=generation+1,
                       lease_until=clock_timestamp()+%s * interval '1 second'
                   FROM picked WHERE runs.id=picked.id RETURNING runs.*""",
                (mode, worker, lease_seconds),
            ).fetchone()
            if not run:
                return None
            owner = (run["tenant_id"], run["user_id"])
            _scope(db, owner)
            request = _event(db, run, "run.queued")
            _require(request and _digest(request) == run["request_digest"], "conflict")
            _require(request["mode"] == run["mode"], "conflict")
            approved = _approved(db, run)
            self._append(db, run, "run.claimed", {})
            return {
                "id": run["id"],
                "session_id": run["session_id"],
                "owner": owner,
                "prompt": request["prompt"],
                "mode": request["mode"],
                "generation": run["generation"],
                "approved": approved and approved["call"],
                "max_tool_calls": request.get("max_tool_calls", 1),
                "required_reads": request.get("required_reads", []),
                "step": approved["step"] if approved else 0,
                "previous": _previous(db, run, approved),
            }

    @contextmanager
    def _leased(self, run_id, generation):
        with self._transaction("worker") as db:
            run = _run(db, run_id)
            _scope(db, (run["tenant_id"], run["user_id"]))
            _owns_lease(db, run, generation)
            yield db, run
            # A slow write may itself cross the original lease deadline.
            _owns_lease(db, run, generation)

    def renew(self, run_id: str, generation: int, lease_seconds: int) -> None:
        _duration(lease_seconds)
        with self._leased(run_id, generation) as (db, _):
            db.execute(
                "UPDATE runs SET lease_until=clock_timestamp()+%s * interval '1 second' WHERE id=%s",
                (lease_seconds, run_id),
            )

    def request_approval(
        self,
        run_id: str,
        generation: int,
        call: dict,
        ttl_seconds: int,
        *,
        usage: int | None = None,
        usage_partial: bool = False,
        attempts: int = 0,
    ) -> None:
        _duration(ttl_seconds)
        tokens = _usage(usage, usage_partial)
        _require(type(attempts) is int and 0 <= attempts <= 3)
        _require(
            isinstance(call, dict) and set(call) == {"id", "name", "path", "version", "policy"}
        )
        _require(call["name"] == "read_document" and _text(call["id"]))
        _require(type(call["version"]) is int and call["version"] > 0)
        _require(call["policy"] == self.policy, "conflict")
        with self._leased(run_id, generation) as (db, run):
            request = _event(db, run, "run.queued")
            _require(request["mode"] in ("demo", "agent"), "conflict")
            previous = _approved(db, run)
            step = previous["step"] + 1 if previous else 1
            _require(step <= request.get("max_tool_calls", 1), "conflict")
            if previous:
                _require(_receipt(db, run, previous), "conflict")
                replay = db.execute(
                    """SELECT 1 FROM events WHERE run_id=%s AND kind='approval.requested'
                       AND data->'call'->>'id'=%s""",
                    (run_id, call["id"]),
                ).fetchone()
                _require(not replay, "conflict")
            _require(_document(db, call["path"])["version"] == call["version"], "conflict")
            row = db.execute(
                """INSERT INTO approvals(run_id, session_id, tenant_id, user_id, digest, expires_at)
                   VALUES (%s,%s,%s,%s,%s,clock_timestamp()+%s * interval '1 second')
                   RETURNING id, digest, expires_at""",
                (
                    run_id,
                    run["session_id"],
                    run["tenant_id"],
                    run["user_id"],
                    _binding(run, call),
                    ttl_seconds,
                ),
            ).fetchone()
            row["expires_at"] = row["expires_at"].isoformat()
            # Usage and attempts sit outside the call, so the digest does not cover them.
            data = {
                **row,
                "call": call,
                "step": step,
                "effect": "read",
                **tokens,
                "attempts": attempts,
            }
            self._append(db, run, "approval.requested", data)
            db.execute(
                """UPDATE runs SET status='awaiting_approval', worker=NULL, lease_until=NULL,
                   approval_until=%s WHERE id=%s""",
                (row["expires_at"], run_id),
            )

    def decide(self, owner: Owner, approval_id: str, digest: str, approve: bool, by: str) -> None:
        """Record the decision, the deciding credential and the permission it relied on."""
        _require(type(approve) is bool and _text(by) and re.fullmatch(r"[\w.-]{1,64}", by))
        with self._transaction("approver", owner) as db:
            row = db.execute("SELECT run_id FROM approvals WHERE id=%s", (approval_id,)).fetchone()
            _require(row, "not_found")
            run = _run(db, row["run_id"])
            _require(run["status"] == "awaiting_approval", "conflict")
            approval = _approval(db, run)
            _require(approval_id == approval["id"] and digest == approval["digest"], "conflict")
            expired = _expired(db, approval)
            if expired:
                decision = "approval.expired"
            elif approve:
                call = approval["call"]
                _require(call["policy"] == self.policy, "conflict")
                _require(_document(db, call["path"])["version"] == call["version"], "conflict")
                decision = "approval.granted"
            else:
                decision = "approval.rejected"
            data = {"id": approval_id, "digest": digest, "by": by, "basis": "approve_flag"}
            self._append(db, run, decision, data)
            db.execute(
                "UPDATE runs SET status=%s WHERE id=%s",
                ("queued" if decision == "approval.granted" else "cancelled", run["id"]),
            )
        # Commit the terminal expiry event before reporting the stale decision.
        _require(not expired, "expired")

    def execute_read(self, run_id: str, generation: int, call: dict) -> dict:
        with self._leased(run_id, generation) as (db, run):
            approved = _approved(db, run)
            _require(approved and call == approved["call"], "conflict")
            _require(
                call["policy"] == self.policy and _binding(run, call) == approved["digest"],
                "conflict",
            )
            receipt = _receipt(db, run, approved)
            if receipt:
                return receipt["result"]
            # Never fetch a newer revision into the worker, even to reject it.
            result = db.execute(
                """SELECT content, version FROM memories
                   WHERE path=%s AND version=%s
                     AND version=(SELECT max(version) FROM memories WHERE path=%s)
                     AND clock_timestamp() < (SELECT expires_at FROM approvals WHERE id=%s)""",
                (call["path"], call["version"], call["path"], approved["id"]),
            ).fetchone()
            _require(not _expired(db, approved), "expired")
            _require(result, "conflict")
            self._append(
                db,
                run,
                "tool.completed",
                {
                    "approval_id": approved["id"],
                    "step": approved["step"],
                    "digest": approved["digest"],
                    "call_id": call["id"],
                    "result": result,
                },
            )
            return result

    def finish(
        self,
        run_id: str,
        generation: int,
        result: str,
        usage: int | None,
        *,
        usage_partial: bool = False,
    ) -> None:
        _require(isinstance(result, str) and "\x00" not in result)
        tokens = _usage(usage, usage_partial)
        with self._leased(run_id, generation) as (db, run):
            if approved := _approved(db, run):
                _require(_receipt(db, run, approved), "conflict")
            if _read_evidence(db, run)["missing"]:
                self._append(db, run, "run.failed", {"error": "required_read_missing", **tokens})
                _release(db, run, "failed")
                return
            self._append(db, run, "run.succeeded", {"result": result, **tokens})
            _release(db, run, "succeeded")

    def fail(
        self,
        run_id: str,
        generation: int,
        error: str,
        usage: int | None = None,
        *,
        usage_partial: bool = False,
    ) -> None:
        _require(_text(error))
        tokens = _usage(usage, usage_partial)
        with self._leased(run_id, generation) as (db, run):
            self._append(db, run, "run.failed", {"error": error, **tokens})
            _release(db, run, "failed")
