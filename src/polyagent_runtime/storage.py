"""One PostgreSQL transaction per operation. Recover effects from their approval-bound receipts."""

import hmac
import json
import os
import re
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from importlib.resources import files
from threading import Lock
from typing import Annotated, Literal
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from . import (
    access,
    alerts,
    artifacts,
    authorization,
    collection,
    continuity,
    desktop,
    guidance,
    mcp_calls,
    mcp_client,
    mcp_tasks,
    retrieval,
    uploads,
)
from . import workspace as ws
from .executor import IMAGE, ExecutionError, Executor, payload
from .gateway import GatewayError, TokenDetail, _endpoint, _hex64, _internal
from .git_snapshot import GitSource, SnapshotError
from .planning import OBSERVATIONS, Assignment, Draft, PlanControl, PlanRevision
from .telemetry import tool_span
from .voice import BLOCK

Owner = tuple[str, str]
DOCUMENT = re.compile(r"/memories/[a-zA-Z0-9_-]{1,64}\.txt")
_CACHE_PARTITION_DOMAIN = "polyagent.cache-partition.v1"


class ModelAdmission(tuple):
    """4-tuple (ordinal, version, names, visual) carrying an optional opaque cache_partition."""

    def __new__(cls, ordinal, version, names, visual, *, cache_partition=None):
        self = super().__new__(cls, (ordinal, version, names, visual))
        self._cache_partition = cache_partition
        return self

    @property
    def cache_partition(self) -> str | None:
        return self._cache_partition

    def __repr__(self) -> str:
        return f"ModelAdmission({self[0]!r}, {self[1]!r}, {self[2]!r}, <visual>)"


MAX_TOOL_CALLS = 8
REQUEST_TOKENS = 8192
MAX_REQUESTS = 32
LIMIT_ERRORS = {"request_limit", "token_limit", "time_limit"}


QUESTION_POLICY = "user-input-v1"


class MemoryPage(authorization.Record):
    search: retrieval.Search | None = Field(default=None, exclude_if=lambda value: value is None)
    project: authorization.Name | None = None
    after: str | None = Field(default=None, pattern=r"^/memories/[a-zA-Z0-9_-]{1,64}\.txt$")
    limit: int = Field(default=16, ge=1, le=32)


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    question: str = Field(min_length=1, max_length=512)


class Read(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(pattern=f"^{DOCUMENT.pattern}$")
    version: int = Field(ge=1, le=2147483647)


class ExactDocument(Read):
    tool: Literal["read_document"]


class ExactOutput(ws.ReadOutput):
    tool: Literal["read_output"]
    source_run: str = Field(pattern=r"^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$")


class ExactTool(mcp_client.Record):
    tool: Literal["mcp_request"]
    name: str = Field(pattern=r"^[a-zA-Z0-9._:/-]{1,256}$")
    arguments: dict[str, str | bool | int | float]
    field: (
        Annotated[int, Field(ge=0, lt=4096)]
        | Annotated[str, Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_-]{0,63}$")]
    )

    @field_validator("arguments")
    @classmethod
    def canonical_arguments(cls, values):
        # PostgreSQL jsonb expands positive exponents and discards the sign of zero.
        return {
            key: int(Decimal(str(v))) if isinstance(v, float) and v.is_integer() else v
            for key, v in values.items()
        }


ExactResult = Annotated[ExactDocument | ExactOutput | ExactTool, Field(discriminator="tool")]


class Limits(BaseModel):
    """The caller can lower the service ceilings for one run."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    requests: int = Field(default=MAX_REQUESTS, ge=1, le=MAX_REQUESTS)
    tokens: int = Field(
        default=MAX_REQUESTS * REQUEST_TOKENS, ge=1, le=MAX_REQUESTS * REQUEST_TOKENS
    )
    seconds: int = Field(default=3600, ge=1, le=3600)


DEFAULT_LIMITS = Limits()
MODES = ("demo", "local", "agent")


class StorageError(ValueError):
    """Safe to expose as an API error code."""


class RunPaused(StorageError):
    """The checkpoint and release have already committed."""


class LimitExceeded(StorageError):
    """The limit and terminal state have already committed."""


def _require(condition, code="invalid"):
    if not condition:
        raise StorageError(code)


def _text(value):
    return isinstance(value, str) and value.strip() and "\x00" not in value


def _path(path):
    _require(isinstance(path, str) and DOCUMENT.fullmatch(path) and not ws.SECRET.search(path))


def _duration(value):
    _require(type(value) is int and 0 < value <= 2**31 - 1)


def _usage(value, partial):
    _require(value is None or (type(value) is int and value >= 0))
    _require(type(partial) is bool and (not partial or value is not None))
    return {"usage": value, "usage_partial": True} if partial else {"usage": value}


def _policy_digests(rules):
    """Use only stored fields. Old policies without a collector had two wire forms."""
    if not rules:
        return (None,)
    body = rules.model_dump(exclude_unset=True)
    stored = _digest(body)
    if "collector" not in body:
        # The first tracing release filled the absent field when sealing a transfer.
        return stored, _digest({**body, "collector": None})
    return (stored,)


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


def _run(db, run_id, missing="not_found"):
    row = db.execute("SELECT * FROM runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone()
    _require(row, missing)
    return row


def _unfenced(db, run_id):
    """Keep an operator stop behind a bounded worker exchange, even after cancellation."""
    run = db.execute("SELECT * FROM runs WHERE id=%s", (run_id,)).fetchone()
    if not run:
        return None
    owner = (run["tenant_id"], run["user_id"])
    _scope(db, owner)
    db.execute(
        "SELECT pg_advisory_xact_lock_shared(hashtext('polyagent.owner'),hashtext(%s))",
        (_digest(owner),),
    )
    if db.execute(
        "SELECT 1 FROM emergency_stops WHERE stop_id=%s", (run["session_id"],)
    ).fetchone():
        return None
    return run


def _owns_lease(db, run, generation):
    # Check the database clock *after* acquiring the row lock.
    _require(type(generation) is int)
    _require(run["status"] == "running" and run["generation"] == generation, "conflict")
    valid = db.execute("SELECT clock_timestamp() < %s AS valid", (run["lease_until"],))
    _require(valid.fetchone()["valid"], "conflict")


def _memory_lock(db, owner, *, write=False):
    # Serialize a revision with admission, without holding locks over HTTP.
    db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,4))"
        if write
        else "SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,4))",
        (_digest(owner),),
    )


def _history_pairs(db, session_id, mode, workspace_image, after):
    return db.execute(
        """SELECT s.id,q.data->>'prompt' AS prompt, s.data->>'result' AS result
                   FROM events q JOIN events s USING(run_id)
                   WHERE q.session_id=%s AND q.kind='run.queued' AND q.data->>'mode'=%s
                     AND (q.data->>'workspace_image') IS NOT DISTINCT FROM %s
                     AND NOT (q.data ? 'planning' OR q.data ? 'task' OR q.data ? 'desktop' OR q.data ? 'exact_result' OR q.data ? 'repair')
                     AND q.data #> '{channel,speech}' IS NULL
                     AND q.data #> '{channel,frame}' IS NULL
                     AND s.kind='run.succeeded' AND s.seq>%s
                   ORDER BY s.seq DESC LIMIT 3""",
        (session_id, mode, workspace_image, after),
    ).fetchall()


def _checkpoint_text(db, run, request, boundary):
    spec = continuity.Continuity.model_validate(request["context_plan"])
    version, rules = authorization.current(db)
    _require(rules and request["continuity_version"] == version, "policy_changed")
    after = db.execute(
        "SELECT history_after FROM sessions WHERE id=%s", (run["session_id"],)
    ).fetchone()["history_after"]

    # Only the same requester, mode and workspace may supply conversation
    # data. Terminal outcomes have one sequence number per run.
    def verified(turns):
        for t in turns:
            _require(not t["obsolete"], "policy_changed")
            rid = t["run_id"]
            _require(not _outstanding(db, rid), "unresolved_effect")
            calls = _completed(db, {**run, "id": rid}) if t["completed"] else []
            _require(len(calls) == t["completed"], "context_changed")
            yield t, calls

    with db.cursor(name="checkpoint_turns") as turns:
        turns.itersize = 128
        turns.execute(
            """SELECT q.seq AS first, q.run_id, q.data->>'prompt' AS prompt,
                  a.id AS event,a.seq AS last,a.kind,a.data->>'result' AS answer,
                  a.data->>'error' AS error,
                  (SELECT count(*) FROM events t WHERE t.run_id=q.run_id AND t.kind='tool.completed') AS completed,
                  (SELECT count(*) FROM events p WHERE p.run_id=q.run_id AND p.kind='policy.model' AND
                    (p.data->>'version')::bigint IS DISTINCT FROM %s) AS obsolete
             FROM events q JOIN events a USING (run_id)
            WHERE q.session_id=%s AND q.kind='run.queued' AND q.seq>%s AND a.seq<%s
              AND a.kind IN ('run.succeeded','run.failed','run.cancelled','approval.rejected','approval.expired')
              AND q.data->>'mode'='agent' AND q.data->>'recipient'=%s
              AND q.data->>'workspace_image' IS NOT DISTINCT FROM %s
              AND NOT (q.data ?| ARRAY['planning','task','desktop','channel','exact_result','repair'])
            ORDER BY a.seq""",
            (
                version,
                run["session_id"],
                after,
                boundary,
                request["recipient"],
                run["workspace_image"],
            ),
        )
        try:
            return continuity.extract(spec, verified(turns), version, after)
        except StorageError:
            raise
        except ValueError:
            raise StorageError("context_changed") from None


def _sent_history(db, run, messages):
    # The harness drops oldest pairs first. Tool proposals have tool_calls,
    # whereas completed turns have a plain assistant message.
    answers = [
        m["content"] for m in messages if m["role"] == "assistant" and not m.get("tool_calls")
    ]
    if not answers:
        return []
    after = db.execute(
        "SELECT history_after FROM sessions WHERE id=%s", (run["session_id"],)
    ).fetchone()["history_after"]
    pairs = list(
        reversed(
            _history_pairs(db, run["session_id"], run["mode"], run["workspace_image"], after)[
                : len(answers)
            ]
        )
    )
    _require([p["result"] for p in pairs] == answers, "memory_changed")
    return [p["id"] for p in pairs]


def _check_context_version(request, version):
    if "repair" in request:
        _require(request["repair_policy"] == version, "policy_changed")
    if hook := request.get("patch_hook"):
        _require(hook["policy"] == version, "policy_changed")
    if pin := request.get("procedure"):
        _require(pin["policy"] == version, "policy_changed")
    if "mcp" in request:
        _require(request.get("mcp_policy") == version, "policy_changed")
    if guide := request.get("workspace_guide"):
        _require(guide["policy"] == version, "policy_changed")
    if "continuity_version" in request:
        _require(request["continuity_version"] == version, "policy_changed")


def _changed_guidance(db, session, request):
    if "workspace_image" not in request:
        return False
    guide = request.get("workspace_guide")
    hook = request.get("patch_hook")
    return db.execute(
        """SELECT 1 FROM sessions s JOIN events q ON q.session_id=s.id
                JOIN events a ON a.run_id=q.run_id AND a.kind='run.succeeded'
               WHERE s.id=%s AND a.seq>s.history_after AND q.kind='run.queued'
                 AND q.data ? 'workspace_image'
                 AND ((q.data->'workspace_guide') IS DISTINCT FROM %s::jsonb
                   OR (q.data->'patch_hook') IS DISTINCT FROM %s::jsonb)
               LIMIT 1""",
        (session, Jsonb(guide) if guide else None, Jsonb(hook) if hook else None),
    ).fetchone()


def _stale_history(db, session):
    # Later answers can repeat an indexed version or an approved read even
    # after the original successful turn falls out of the context window.
    version, rules = authorization.current(db)
    unavailable = authorization.unavailable(db, rules)
    return db.execute(
        """WITH refs AS (
               SELECT p.run_id,p.data->'call' AS doc
                 FROM sessions s JOIN events p ON p.session_id=s.id AND p.seq>s.history_after
                 JOIN events t ON t.run_id=p.run_id AND t.kind='tool.completed'
                              AND t.data->>'approval_id'=p.data->>'id'
                WHERE s.id=%s AND p.kind IN ('approval.requested','approval.revised')
                  AND p.data#>>'{call,name}'='read_document'
                  AND NOT (p.data->'call' ? 'exact_result')
               UNION ALL
               SELECT q.run_id,i.doc
                 FROM sessions s JOIN events q ON q.session_id=s.id AND q.seq>s.history_after
                 CROSS JOIN LATERAL jsonb_array_elements(q.data#>'{memory_index,items}') AS i(doc)
                WHERE s.id=%s AND q.kind='run.queued' AND q.data ? 'memory_index'
           )
           SELECT 1 FROM refs r JOIN events a ON a.run_id=r.run_id AND
             a.kind IN ('run.succeeded','run.failed','run.cancelled','approval.rejected','approval.expired')
            WHERE r.doc->>'path'=ANY(%s) OR (r.doc->>'version')::bigint IS DISTINCT FROM
                  (SELECT max(m.version) FROM memories m WHERE m.path=r.doc->>'path')
           UNION ALL
           SELECT 1 FROM sessions s JOIN events e ON s.id=e.session_id
                JOIN memory_decisions d ON d.withdrawn=e.id
             WHERE s.id=%s AND e.seq>s.history_after
           UNION ALL
           SELECT 1 FROM sessions s JOIN events q ON s.id=q.session_id
                JOIN memory_decisions d ON (q.data#>'{procedure,outcomes}') ? d.withdrawn
             WHERE s.id=%s AND q.seq>s.history_after AND q.kind='run.queued'
           UNION ALL
           SELECT 1 FROM sessions s JOIN events q ON s.id=q.session_id JOIN events a ON a.run_id=q.run_id
            WHERE s.id=%s AND q.seq>s.history_after AND q.kind='run.queued' AND a.kind='run.succeeded'
              AND q.data ? 'context_plan' AND (q.data->>'continuity_version')::bigint IS DISTINCT FROM %s
            LIMIT 1""",
        (session, session, list(unavailable), session, session, session, version),
    ).fetchone()


def _stale_policy_history(db, session):
    """Any prior model decision in the active history window from another policy version."""
    version, rules = authorization.current(db)
    if not rules:
        return False
    return db.execute(
        """SELECT 1 FROM sessions s JOIN events p ON p.session_id=s.id
            WHERE s.id=%s AND p.seq>s.history_after AND p.kind='policy.model'
              AND (p.data->>'version')::bigint IS DISTINCT FROM %s
            LIMIT 1""",
        (session, version),
    ).fetchone()


def _check_summaries(db, request):
    """Follow only reviews selected for delivery, including their own inputs."""
    version, rules = authorization.current(db)
    unavailable = authorization.unavailable(db, rules)
    pending = [request]
    visited = set()
    while pending:
        current = pending.pop()
        for label in current.get("summaries", {}):
            source = current["prerequisites"][label]["run_id"]
            if source in visited:
                continue
            visited.add(source)
            row = db.execute(
                """SELECT run_id AS id, session_id, tenant_id, user_id, data FROM events
                   WHERE run_id=%s AND kind='run.queued'""",
                (source,),
            ).fetchone()
            _require(row, "conflict")
            _require(
                not db.execute(
                    """SELECT 1 FROM events e JOIN memory_decisions d ON d.withdrawn=e.id
                   WHERE e.run_id=%s""",
                    (source,),
                ).fetchone(),
                "memory_changed",
            )
            for call, _, _ in _completed(db, row):
                if call["name"] == "read_document":
                    _require(
                        call["path"] not in unavailable
                        and _latest_version(db, call["path"]) == call["version"],
                        "memory_changed",
                    )
            _check_context_version(row["data"], version)
            pending.append(row["data"])


def _memory_page(db, rules, owner, recipient, page):
    """Return metadata only. Apply the current labels even to old revisions."""
    subject = rules and rules.subject(owner, recipient)
    _require(subject and not subject.channel, "policy_access")
    needed = {subject.initial}
    if page.project:
        needed.add(page.project)
    _require(rules.eligible(subject, needed), "policy_access")
    if page.search:
        _require(page.after is None)
        needed.update(rules.classify(page.search.text))
        _require(rules.eligible(subject, needed), "policy_access")
    unavailable = authorization.unavailable(db, rules)
    documents = {}
    eligible = {
        path
        for path in rules.documents
        if rules.document_projects.get(path) == page.project
        and DOCUMENT.fullmatch(path)
        and not ws.SECRET.search(path)
        and path > (page.after or "")
        and rules.eligible(subject, needed | rules.document_labels(path) | rules.classify(path))
    }
    allowed = sorted(eligible - unavailable)
    items = []
    labels = set(needed)
    if allowed:
        # Only the trusted store inspects bodies for current content markers.
        with db.cursor(name="memory_index") as cursor:
            cursor.itersize = page.limit + 1
            cursor.execute(
                """SELECT DISTINCT ON (path COLLATE "C") path,version,content,handling,retired
                       FROM memories WHERE path=ANY(%s)
                       ORDER BY path COLLATE "C",version DESC""",
                (allowed,),
            )
            for row in cursor:
                if row["retired"]:
                    continue
                path = row["path"]
                effective = (
                    rules.document_labels(path)
                    | set(row["handling"])
                    | rules.classify([path, row["content"]])
                )
                if not rules.eligible(subject, needed | effective):
                    continue
                if page.search:
                    if row["content"]:
                        documents[path] = row
                        labels.update(effective)
                    continue
                if len(items) == page.limit:
                    _require(
                        authorization.unavailable(db, rules) & eligible == unavailable & eligible,
                        "memory_changed",
                    )
                    return {"items": items, "next": items[-1]["path"]}, labels
                items.append({"path": path, "version": row["version"]})
                labels.update(effective)
    if page.search:
        items = retrieval.rank(documents, page.search, rules.catalog, page.limit)
    _require(
        authorization.unavailable(db, rules) & eligible == unavailable & eligible, "memory_changed"
    )
    return {"items": items, "next": None}, labels


def _memory_labels(db, path, version):
    row = db.execute(
        "SELECT handling FROM memories WHERE path=%s AND version=%s", (path, version)
    ).fetchone()
    return set(row["handling"]) if row else set()


def _latest_version(db, path):
    return db.execute(
        "SELECT max(version) AS version FROM memories WHERE path=%s", (path,)
    ).fetchone()["version"]


def _document(db, path, *, body=False):
    _path(path)
    columns = sql.SQL("version, content" if body else "version")
    row = db.execute(
        sql.SQL(
            "SELECT {},retired FROM memories WHERE path=%s ORDER BY version DESC LIMIT 1"
        ).format(columns),
        (path,),
    ).fetchone()
    _require(row and not row.pop("retired"), "not_found")
    return row


def _snapshot(db, session_id, version=None, *, body=True):
    columns = sql.SQL("version,digest,files,git_source" if body else "version,digest")
    row = db.execute(
        sql.SQL("""SELECT {} FROM workspace_revisions WHERE session_id=%s
               AND (%s::bigint IS NULL OR version=%s) ORDER BY version DESC LIMIT 1""").format(
            columns
        ),
        (session_id, version, version),
    ).fetchone()
    if not row:
        _require(not version, "not_found")
        row = {"version": 0, "digest": _digest({}), "files": {}}
    if body:
        _require(row["digest"] == _digest(row["files"]), "conflict")
        if row.get("git_source") is None:
            row.pop("git_source", None)
    return row


def _validate_upload(tree, source):
    try:
        ws.validate(tree)
        if source is not None:
            _require(isinstance(source, GitSource))
            source.check(tree)
    except (ws.WorkspaceError, SnapshotError) as exc:
        raise StorageError(str(exc)) from None


def _publish(db, owner, session_id, tree, base, source=None):
    digest = _digest(tree)
    row = db.execute(
        """INSERT INTO workspace_revisions(session_id,tenant_id,user_id,version,digest,files,git_source)
           VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING version,digest""",
        (
            session_id,
            *owner,
            base + 1,
            digest,
            Jsonb(tree),
            Jsonb(source.model_dump()) if source else None,
        ),
    ).fetchone()
    _require(row, "conflict")
    return row


def _event(db, run, kind):
    event = db.execute(
        "SELECT data FROM events WHERE run_id=%s AND kind=%s", (run["id"], kind)
    ).fetchone()
    return event["data"] if event else None


def _binding(run, call):
    return _digest([run["tenant_id"], run["user_id"], run["session_id"], run["id"], call])


def _arguments(call):
    if call["name"] == "read_document":
        return {"path": call["path"], "version": call["version"]}
    return call["args"]


def _approval(db, run):
    request = db.execute(
        """SELECT data FROM events WHERE run_id=%s AND kind IN ('approval.requested','approval.revised','input.requested')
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
        "effect": data.get("effect", "read"),
        **{k: data[k] for k in ("replaces", "by", "basis", "authority", "origin") if k in data},
        "expires_at": row["expires_at"].isoformat(),
    }


def _tool_authority(db, run, call, *, prior=None, reviewer=None):
    """Approval readers can see the bound actor without seeing the prompt."""
    version, rules = authorization.current(db)
    if not rules:
        _require("exact_result" not in call, "policy_access")
        return {}
    if prior:
        evidence = prior.get("authority", {})
        _require(evidence.get("version") == version, "policy_changed")
        actor = evidence["subject"]
    else:
        request = _event(db, run, "run.queued")
        _check_context_version(request, version)
        actor = request.get("recipient")
    subject, labels, _, permissions = authorization.context(db, rules, run, actor, call)
    if not prior:
        _require(authorization.matches(subject, request), "policy_access")
    name = call["name"]
    _require(permissions and name in permissions[1], "policy_tool")
    if name == "workspace_patch":
        _require(call.get("hook") == rules.patch_binding(subject, version), "policy_changed")
        _require(rules.allows_patch(subject, labels), "policy_tool")
        if call.get("hook"):
            for alias in subject.patch_names:
                _require(set(call["changes"]) <= set(rules.patch_hooks[alias].paths), "policy_tool")
            _require(reviewer is None or reviewer != actor, "role_mismatch")
    results = {rules.results[name]}
    if name == mcp_calls.NAME:
        alias = call["server"]
        _require(rules.permits_mcp(subject, labels, alias), "policy_tool")
        selected = rules.mcp[alias]
        _require(
            version == call["version"] and selected.identity(alias) == call["identity"],
            "policy_changed",
        )
        if call.get("roots"):
            _require(
                run["workspace_image"]
                and call["workspace"] == _snapshot(db, run["session_id"], body=False),
                "conflict",
            )
        results.add(selected.result)

    def check_access():
        _require(rules.eligible(subject, labels | results), "policy_access")
        if reviewer:
            person = rules.subject((run["tenant_id"], run["user_id"]), reviewer)
            _require(
                person and person.approve and rules.eligible(person, labels | results),
                "policy_reviewer",
            )

    if name == "read_document":
        label = rules.documents.get(call["path"])
        _require(label, "policy_source")
        # A pending or rejected proposal can itself confirm that a
        # project path and version exist. Protect its metadata immediately.
        if project := rules.document_projects.get(call["path"]):
            labels.add(project)
        results.update(rules.document_labels(call["path"]))
        # Resolve both principals against the registered path before
        # inspecting a particular revision or its retained classifications.
        check_access()
        _require(call["path"] not in authorization.unavailable(db, rules), "memory_changed")
        results.update(_memory_labels(db, call["path"], call["version"]))
    check_access()
    if "exact_result" in call:
        _require(call["recipient"] == actor and not subject.channel, "policy_access")
        _require(
            all("exact" in rules.classes[c].delivery for c in labels | results), "policy_access"
        )
    disclosure = {}
    if rules.alternates:
        # Show the policy ceiling for the result. Other conditions and
        # classifications at the actual send can still narrow this set.
        eligible = rules.eligible(subject, labels | results)[0]
        disclosure["model_recipients"] = [
            {
                "target": key,
                "deployment": rules.targets[key].deployment,
                "external": rules.targets[key].external,
                "region": rules.targets[key].region,
            }
            for key in sorted(eligible)
        ]
    return {
        "authority": {
            **disclosure,
            "version": version,
            "subject": actor,
            "purpose": subject.purpose,
            "labels": sorted(labels),
            "results": sorted(results),
        }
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
        """SELECT q.data AS proposal, g.data AS grant_data, t.data AS receipt, t.seq
           FROM events q JOIN approvals a ON a.id=q.data->>'id' AND a.run_id=q.run_id
             AND a.digest=q.data->>'digest'
           JOIN events g ON g.run_id=q.run_id AND g.kind=
             CASE WHEN q.kind='input.requested' THEN 'input.answered' ELSE 'approval.granted' END
             AND g.data->>'id'=q.data->>'id' AND g.seq>q.seq
           JOIN events t ON t.run_id=q.run_id AND t.kind='tool.completed'
             AND t.data->>'approval_id'=q.data->>'id' AND t.seq>g.seq
           WHERE q.run_id=%s AND q.kind IN ('approval.requested','approval.revised','input.requested')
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
        completed.append((call, receipt, row["seq"]))
    return completed


def _result_origin(request):
    if "exact_result" in request:
        return "tool_receipt"
    if "repair" in request:
        return "check_report"
    return "demo" if request["mode"] == "demo" else "model"


def _browser_observations(db, run):
    """Show what each approved page operation returned, separate from the answer."""
    pages = []
    for call, receipt, seq in _completed(db, run):
        if call["name"] not in ("workspace_browser", "workspace_interact"):
            continue
        command = receipt["result"]["command"]
        _require(
            command["input_sha256"] == call["input_sha256"] and command["image"] == call["image"],
            "conflict",
        )
        page = {
            "seq": seq,
            "call_id": call["id"],
            "approval_id": receipt["approval_id"],
            "revision": call["version"],
            "tool": call["name"],
            "status": command["status"],
        }
        if command["status"] == "observed":
            observation = command["observation"]
            navigation = call.get("browser", call["args"])
            page.update(
                tab=navigation["tab"],
                frames=observation["frames"],
                aria=observation["aria"],
                aria_truncated=observation.get("aria_truncated", observation["truncated"]),
                effect=observation.get("effect"),
                untrusted=True,
            )
        pages.append(page)
    return pages


def _exact_reads(target, request, reads):
    if isinstance(target, ExactOutput):
        _require("mcp" not in request and not reads, "invalid_exact_result")
        return []
    if isinstance(target, ExactDocument):
        required = [target.model_dump(exclude={"tool"})]
        _require("mcp" not in request and (not reads or reads == required), "invalid_exact_result")
        return required
    _require(
        isinstance(target, ExactTool)
        and "mcp" in request
        and not reads
        and request.get("mcp_sampling", target.name) == target.name,
        "invalid_exact_result",
    )
    try:
        encoded = json.dumps(
            target.arguments, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
        mcp_calls.Request(kind="tools", name=target.name, arguments_json=encoded).arguments()
    except ValueError:
        raise StorageError("invalid_exact_result") from None
    return []


def _match_exact(request, call):
    target = request["exact_result"]
    _require(call["name"] == target["tool"], "exact_mismatch")
    if call["name"] == "read_output":
        _require(
            call["args"] == {k: target[k] for k in ws.ReadOutput.model_fields}
            and call["source"]["run_id"] == target["source_run"],
            "exact_mismatch",
        )
        return
    if call["name"] == "read_document":
        _require(
            call["path"] == target["path"] and call["version"] == target["version"],
            "exact_mismatch",
        )
        return
    _require(
        call["server"] == request["mcp"]
        and call["version"] == request["mcp_policy"]
        and call["args"]["kind"] == "tools"
        and call["args"]["name"] == target["name"]
        and _digest(call["arguments"]) == _digest(target["arguments"]),
        "exact_mismatch",
    )


def _exact_receipt(db, run, request):
    recipient = request["recipient"]
    chain = _completed(db, run)
    _require(len(chain) == 1, "exact_missing")
    call, receipt, _ = chain[0]
    grant = _approved(db, run)
    target = request["exact_result"]
    _require(
        grant
        and grant["id"] == receipt["approval_id"]
        and grant["call"] == call
        and call.get("recipient") == recipient
        and call.get("exact_result") == target
        and _digest(request) == run["request_digest"],
        "conflict",
    )
    _match_exact(request, call)
    return grant, receipt["result"]


def _exact_value(db, run, request):
    """Resolve only an approved receipt. Never use generated text as a substitute."""
    actor = access.active.get()
    recipient = request["recipient"]
    _require(not actor or actor.actor == recipient, "policy_access")
    grant, result = _exact_receipt(db, run, request)
    call = grant["call"]
    version, rules = authorization.current(db)
    _require(rules and grant["authority"]["version"] == version, "policy_changed")
    subject, labels, _, permissions = authorization.context(db, rules, run, recipient, result)
    _require(
        permissions
        and authorization.matches(subject, request)
        and all("exact" in rules.classes[c].delivery for c in labels),
        "policy_access",
    )
    if call["name"] == "read_document":
        _require(
            call["path"] not in authorization.unavailable(db, rules)
            and _document(db, call["path"])["version"] == call["version"],
            "memory_changed",
        )
    if call["name"] == "read_output":
        page = _requested_page(db, run, request, call["args"])
        _require(
            page["source"] == call["source"] and all(result.get(k) == v for k, v in page.items()),
            "conflict",
        )
        value = page["text"]
    elif call["name"] == mcp_calls.NAME:
        value = mcp_calls.selected_text(result["data"], call["exact_result"]["field"])
    else:
        value = result["content"]
    _require(isinstance(value, str), "exact_missing")
    _require(not ws.SECRET.search(value), "sensitive_content")
    return value


def _exact_events(db, run, request, rows):
    for row in rows:
        if row["kind"] == "run.succeeded":
            _require(row["data"]["result"] == _exact_value(db, run, request), "conflict")
        if row["kind"] in ("tool.completed", "answer.deferred"):
            # Only the selected value may leave, and only at terminal delivery.
            row["data"].pop("result", None)


def _output_page(db, run, page, *, include_inline=False):
    chain = _completed(db, run)
    _require(page.step <= len(chain), "not_found")
    source, receipt, seq = chain[page.step - 1]
    result = receipt["result"]
    _require(source["name"] == "run_command" and receipt["step"] == page.step, "not_found")
    command = result["command"]
    recorded = result.get("output_files", {}).get(page.stream)
    ref = ws.output_files(command, page.step, include_inline=include_inline).get(page.stream)
    _require(ref, "not_found")
    # Only a separate exact delivery can select inline text. It has no file
    # entry in the original receipt. A missing paged reference is never inline.
    _require(
        command.get("image") == source["image"]
        and command.get("input_sha256") == source["input_sha256"]
        and (
            recorded == ref if recorded is not None else ref["characters"] <= ws.INLINE_OUTPUT_LIMIT
        ),
        "conflict",
    )
    text = command[page.stream]
    _require(page.offset < len(text), "range_unavailable")
    end = min(page.offset + page.length, len(text))
    return {
        "source": {
            **ref,
            "seq": seq,
            "call_id": source["id"],
            "version": source["version"],
            "binding": receipt["digest"],
        },
        "text": text[page.offset : end],
        "offset": page.offset,
        "next": end if end < len(text) else None,
    }


def _requested_page(db, run, request, args):
    page = ws.ReadOutput(**args)
    target = request.get("exact_result")
    if not target:
        return _output_page(db, run, page)
    _require(target["tool"] == "read_output", "exact_mismatch")
    # A follow-up can only quote the same recipient's terminal run in this session.
    source = db.execute(
        """SELECT r.* FROM runs r JOIN events q ON q.run_id=r.id AND q.kind='run.queued'
           WHERE r.id=%s AND r.session_id=%s AND r.tenant_id=%s AND r.user_id=%s
             AND r.status IN ('succeeded','failed','cancelled') AND q.data->>'recipient'=%s""",
        (
            target["source_run"],
            run["session_id"],
            run["tenant_id"],
            run["user_id"],
            request["recipient"],
        ),
    ).fetchone()
    _require(source, "not_found")
    result = _output_page(db, source, page, include_inline=True)
    _require(len(result["text"]) == page.length, "range_unavailable")
    result["source"]["run_id"] = source["id"]
    return result


def _previous(db, run, approval):
    if not approval or approval["step"] == 1:
        return []
    rows = _completed(db, run, excluding=approval["id"])
    _require(len(rows) == approval["step"] - 1, "conflict")
    return [(call, receipt["result"]["content"]) for call, receipt, _ in rows]


def _read_evidence(db, run):
    required = _event(db, run, "run.queued").get("required_reads", [])
    completed = []
    for call, receipt, _ in _completed(db, run):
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


def _workspace_chain(db, run, request, *, revisions=None):
    version, digest = request["input_revision"], request["input_digest"]
    observed = {}
    completed = _completed(db, run)
    if revisions is not None:
        # An orphan receipt must never become a branch point.
        logged = db.execute(
            "SELECT seq FROM events WHERE run_id=%s AND kind='tool.completed' ORDER BY seq",
            (run["id"],),
        ).fetchall()
        _require([row["seq"] for row in logged] == [seq for _, _, seq in completed], "conflict")
    for call, receipt, seq in completed:
        if call["name"] in ("read_document", "ask_user", mcp_calls.NAME):
            continue
        _require(
            call["image"] == request["workspace_image"]
            and call["policy"] == ws.POLICY
            and call["version"] == version
            and call["workspace_sha256"] == digest,
            "conflict",
        )
        if call["name"] == "workspace_patch":
            published = receipt["result"]["published"]
            _require(
                published["version"] == version + 1 and published["digest"] == call["next_sha256"],
                "conflict",
            )
            version, digest = published["version"], published["digest"]
            if revisions is not None:
                revisions.append((seq, version, digest))
        if call["name"] == "run_command":
            command = receipt["result"]["command"]
            _require(
                command["input_sha256"] == call["input_sha256"]
                and command["image"] == call["image"],
                "conflict",
            )
            entries = observed.setdefault(tuple(call["args"]["argv"]), [])
            if entries and entries[-1][0]["version"] != version:
                entries.clear()
            entries.append((call, command, receipt["approval_id"]))
    return version, digest, observed


def _check_slots(required):
    for item in required:
        for index in range(item.get("executions", 1)):
            yield item, index


def _checks(db, run):
    """A later edit invalidates all checks, even if it restores identical text."""
    request = _event(db, run, "run.queued")
    required = request.get("required_checks", [])
    if not required:
        return []
    version, digest, observed = _workspace_chain(db, run, request)
    results = []
    for item, index in _check_slots(required):
        entries = observed.get(tuple(item["argv"]), [])
        result = {"argv": item["argv"], "revision": version, "digest": digest, "status": "missing"}
        if "executions" in item:
            _require(len(entries) <= item["executions"], "conflict")
            result.update(execution=index + 1, executions=item["executions"])
        else:
            # A legacy check tests only the latest completion of that argv.
            entries = entries[-1:]
        if index < len(entries):
            call, command, approval_id = entries[index]
            status = (
                "stale_revision"
                if call["version"] != version
                else ws.assess(item["stdout_sha256"], command)
            )
            if (
                status == "passed"
                and "artifact_sha256" in item
                and command.get("artifact", {}).get("sha256") != item["artifact_sha256"]
            ):
                status = "wrong_artifact"
            result.update(
                status=status, call_id=call["id"], approval_id=approval_id, tested=call["version"]
            )
        results.append(result)
    return results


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
               WHERE run_id=%s AND kind=%s AND data->>'id'=%s""",
            (
                run["id"],
                "input.answered" if approval["effect"] == "input" else "approval.granted",
                approval["id"],
            ),
        ).fetchone()
        _require(
            granted and (granted["id"], granted["digest"]) == (approval["id"], approval["digest"]),
            "conflict",
        )
    return approval


def _limits(db, run):
    request = _event(db, run, "run.queued")
    limits = Limits(**request.get("limits", {}))
    # A recovered worker must not dispatch a second proposal for the same read.
    return limits.model_copy(update={"requests": 1}) if "repair" in request else limits


def _meter(db, run, *, shared=False):
    row = db.execute(
        """SELECT count(*) AS requests, sum(tokens) AS reported_tokens,
              count(*) FILTER (WHERE finished_at IS NULL) AS pending,
              count(*) FILTER (WHERE finished_at IS NOT NULL AND tokens IS NULL) AS unreported,
              coalesce(sum(reserved) FILTER (WHERE tokens IS NULL),0) AS reserved_tokens
           FROM model_attempts WHERE run_id=%s OR
               (%s AND run_id IN (SELECT id FROM runs WHERE plan_id=%s))""",
        (run["id"], shared, run["id"]),
    ).fetchone()
    if row["reported_tokens"] is not None:
        row["reported_tokens"] = int(row["reported_tokens"])
    return row


def _attempts(db, run_id):
    rows = db.execute(
        """SELECT ordinal AS attempt, generation, policy_seq, tokens AS reported_tokens,
            CASE WHEN finished_at IS NOT NULL THEN 'settled'
                 WHEN dispatch_at IS NOT NULL THEN 'dispatched' ELSE 'reserved' END AS state,
            prompt_tokens, completion_tokens, cached_tokens, invalid_detail
            FROM model_attempts WHERE run_id=%s ORDER BY ordinal""",
        (run_id,),
    ).fetchall()
    for row in rows:
        for key in ("reported_tokens", "prompt_tokens", "completion_tokens", "cached_tokens"):
            if row[key] is not None:
                row[key] = int(row[key])
    return rows


def _time_remaining(db, run):
    return (
        not run["deadline"]
        or db.execute("SELECT clock_timestamp() < %s AS live", (run["deadline"],)).fetchone()[
            "live"
        ]
    )


def _followups(db, plan_id, exclude=None):
    # One outstanding proposal can still need one model turn after its
    # effect. Keep its place across approval, pause, handoff and recovery.
    return db.execute(
        """SELECT count(*) AS n FROM runs WHERE plan_id=%s AND followup
           AND id IS DISTINCT FROM %s AND status IN ('queued','running','awaiting_approval')""",
        (plan_id, exclude),
    ).fetchone()["n"]


def _budget(db, plan_id):
    plan = db.execute("SELECT id,deadline FROM runs WHERE id=%s", (plan_id,)).fetchone()
    _require(plan and plan["deadline"], "conflict")
    limits = _limits(db, plan)
    usage = _meter(db, plan, shared=True)
    held = _followups(db, plan_id)
    return {
        "plan_id": plan_id,
        "limits": limits.model_dump(),
        "deadline": plan["deadline"].isoformat(),
        "model_usage": usage,
        "held_followups": held,
        "remaining": {
            "requests": max(0, limits.requests - usage["requests"] - held),
            "tokens": max(
                0,
                limits.tokens
                - (usage["reported_tokens"] or 0)
                - usage["reserved_tokens"]
                - held * REQUEST_TOKENS,
            ),
        },
    }


def _followup_requests(request, call):
    if "repair" in request:
        # The approved source read is the only step followed by a model request.
        return int(call["name"] == "workspace_read")
    return 1 if "exact_result" not in request or "mcp_sampling" in request else 0


def _check_capacity(used, limits, additional):
    _require(used["requests"] + additional <= limits.requests, "request_limit")
    allocated = (used["reported_tokens"] or 0) + used["reserved_tokens"]
    _require(allocated + additional * REQUEST_TOKENS <= limits.tokens, "token_limit")


def _capacity(db, run, *, additional=1):
    # Serialize a shared reservation with every sibling and late settlement.
    # The run lock is already held. The second query sees the preceding commit.
    if run["plan_id"]:
        plan = _run(db, run["plan_id"])
        _require(
            plan["status"] == "succeeded"
            and plan["session_id"] == (run["parent_session"] or run["session_id"]),
            "conflict",
        )
        _require(_time_remaining(db, plan), "time_limit")
        others = _followups(db, plan["id"], run["id"])
        _check_capacity(_meter(db, plan, shared=True), _limits(db, plan), additional + others)
    used = _meter(db, run)
    _check_capacity(used, _limits(db, run), additional)
    return used["requests"] + additional


def _remote_task(db, run, op):
    row = db.execute(
        """SELECT data FROM events WHERE run_id=%s AND kind IN ('mcp.created','mcp.progress')
        AND data->>'call_id'=%s ORDER BY seq DESC LIMIT 1""",
        (run["id"], op["call_id"]),
    ).fetchone()
    if row:
        _require(
            all(row["data"][k] == op[k] for k in ("approval_id", "digest", "call_id", "step")),
            "conflict",
        )
        return row["data"]["task"]


def _interaction(db, run, op):
    rows = db.execute(
        """SELECT kind, data FROM events WHERE run_id=%s AND data->>'call_id'=%s
        AND kind IN ('mcp.prompt','mcp.answer','mcp.decision','mcp.sending','mcp.sent',
            'mcp.sampling','mcp.sample','mcp.release') ORDER BY seq""",
        (run["id"], op["call_id"]),
    ).fetchall()
    return {r["kind"].split(".")[1]: r["data"] for r in rows}


def _clean_input(rules, value):
    _require(
        not rules.classify(value) and not ws.SECRET.search(json.dumps(value, ensure_ascii=False)),
        "policy_access",
    )


def _task_clock(db):
    return db.execute("SELECT clock_timestamp() AS now").fetchone()["now"]


def _outstanding(db, run_id):
    row = db.execute(
        """SELECT s.data FROM events s WHERE s.run_id=%s AND s.kind='tool.started'
             AND NOT EXISTS (SELECT 1 FROM events t WHERE t.run_id=s.run_id
                 AND t.kind='tool.completed' AND t.data->>'call_id'=s.data->>'call_id')""",
        (run_id,),
    ).fetchone()
    return row and row["data"]


def _pause(db, run):
    return db.execute(
        "SELECT * FROM pauses WHERE run_id=%s AND resumed_at IS NULL", (run["id"],)
    ).fetchone()


def _checkpoint(db, run, tag):
    row = db.execute(
        """SELECT seq,data FROM events WHERE run_id=%s AND kind='run.paused'
           AND data->>'id'=%s""",
        (run["id"], tag),
    ).fetchone()
    _require(row, "conflict")
    return {**row["data"], "cursor": row["seq"]}


def _can_stream(rules, subject, labels):
    # A marker may straddle two frames. Require clearance for every possible
    # marker class before disclosing any prefix.
    possible = labels | set(rules.markers.values())
    return rules.eligible(subject, possible) and all(
        "partial" in rules.classes[c].delivery for c in possible
    )


def _playback(db, run, report, answer, delivered):
    """Only the first claim can start playback. Progress is a confirmed lower bound."""
    item = db.execute(
        "SELECT playback FROM speech_turns WHERE run_id=%s FOR UPDATE", (run,)
    ).fetchone()
    _require(item, "conflict")
    prior = item["playback"]
    policy, _ = authorization.current(db)
    if report.kind == "inspect":
        if prior:
            return prior
        _require(not delivered, "conflict")
        return {"status": "ready", "answer": sha256(answer.encode()).hexdigest()}
    if report.kind == "discard":
        _require(
            not delivered
            and not prior
            and not report.played
            and not report.generated
            and not report.digest,
            "conflict",
        )
        state = {"status": "interrupted", "generated": 0, "played": 0, "policy": policy}
        db.execute("UPDATE speech_turns SET playback=%s WHERE run_id=%s", (Jsonb(state), run))
        return state
    _require(report.digest and report.generated > 0, "invalid")
    if report.kind == "start":
        _require(not delivered and not prior and report.played == 0, "conflict")
    else:
        _require(
            prior
            and prior["status"] == "playing"
            and prior["policy"] == policy
            and prior["digest"] == report.digest
            and prior["generated"] == report.generated,
            "conflict",
        )
        _require(
            prior["played"] <= report.played <= min(report.generated, prior["played"] + BLOCK),
            "conflict",
        )
        _require((report.kind == "complete") == (report.played == report.generated), "conflict")
        _require(report.kind == "interrupted" or prior["played"] < report.played, "conflict")
    state = {
        "status": "playing" if report.kind in ("start", "progress") else report.kind,
        "policy": policy,
        "generated": report.generated,
        "digest": report.digest,
        "played": report.played,
    }
    db.execute("UPDATE speech_turns SET playback=%s WHERE run_id=%s", (Jsonb(state), run))
    return state


def _release(db, run, status):
    if status in ("succeeded", "failed", "cancelled"):
        db.execute("UPDATE visual_inputs SET pixels=NULL WHERE run_id=%s", (run["id"],))
    db.execute(
        "UPDATE runs SET status=%s, worker=NULL, lease_until=NULL WHERE id=%s",
        (status, run["id"]),
    )


def _procedure_sources(db, owner, outcomes, reads):
    # Source sessions can clear their history. Follow the immutable terminal
    # event IDs and pinned document versions independently of that cursor.
    _memory_lock(db, owner)
    unavailable = authorization.unavailable(db, authorization.current(db)[1])
    _require(
        not db.execute(
            "SELECT 1 FROM memory_decisions WHERE withdrawn=ANY(%s)", (outcomes,)
        ).fetchone(),
        "memory_changed",
    )
    for ref in reads:
        _require(
            ref["path"] not in unavailable and _latest_version(db, ref["path"]) == ref["version"],
            "memory_changed",
        )


def _procedure_scope(db, run, request):
    if pin := request.get("procedure"):
        _check_context_version(request, authorization.current(db)[0])
        _procedure_sources(
            db,
            (run["tenant_id"], run["user_id"]),
            pin["outcomes"],
            request.get("required_reads", []),
        )


def _repair_recipient(db, request):
    _check_context_version(request, authorization.current(db)[0])
    actor = access.active.get()
    _require(not actor or actor.actor == request["recipient"], "policy_access")


def _repair_scope(db, run, request, call):
    """Constrain new proposals, operator corrections and replay to the same operation."""
    _check_context_version(request, authorization.current(db)[0])
    repair = request["repair"]
    history = _completed(db, run)
    index = next((i for i, (c, _, _) in enumerate(history) if c["id"] == call["id"]), len(history))
    args = _arguments(call)
    if index in (0, 3):
        return call["name"] == "run_command" and args == {
            "argv": request["required_checks"][0]["argv"]
        }
    if index not in (1, 2) or not ws.reproduced(repair, history[0][1]["result"]["command"]):
        return False
    if index == 1:
        return call["name"] == "workspace_read" and args == {"path": repair["path"], "offset": 0}
    if call["name"] != "workspace_patch":
        return False
    changes = ws.Patch.model_validate(args).changes
    if len(changes) != 1:
        return False
    change = changes[0]
    return (
        change.kind == "replace"
        and change.path == repair["path"]
        and change.before
        and change.before in history[1][1]["result"]["text"]
        and change.after.strip()
        and change.after != change.before
    )


def _expand_pages(steps, completed):
    """Resolve offsets only from earlier, approved receipts. Never inspect unread files."""
    if not any(s.get("all_pages") for s in steps):
        return steps
    expanded = []
    positions = {}
    for number, step in enumerate(steps, 1):
        positions[number] = len(expanded) + 1
        args = step["args"]
        if step["tool"] == "read_output":
            args = {**args, "step": positions[args["step"]]}
        expanded.append({"tool": step["tool"], "args": args})
        while step.get("all_pages") and len(expanded) <= len(completed):
            call, receipt, _ = completed[len(expanded) - 1]
            _require(call["name"] == step["tool"] and _arguments(call) == args, "outside_task")
            offset = receipt["result"]["next"]
            if offset is None:
                break
            _require(type(offset) is int and offset > args["offset"], "conflict")
            args = {**args, "offset": offset}
            expanded.append({"tool": step["tool"], "args": args})
    return expanded


def _task_scope(db, run, request, call):
    """Validate pinned operations. Return the slot for a new counted command, if any."""
    slot = None
    _require(("desktop" in request) == (call["name"] in desktop.TOOLS), "outside_task")
    if "repair" in request:
        _require(_repair_scope(db, run, request, call), "outside_task")
    if call["name"] in ("run_command", "open_terminal"):
        for item in request.get("required_checks", []):
            if "executions" in item and item["argv"] == call["args"].get("argv"):
                # Interactive receipts cannot attest to exact standard output.
                _require(call["name"] == "run_command", "outside_task")
                version, _, observed = _workspace_chain(db, run, request)
                prior = observed.get(tuple(item["argv"]), [])
                # Re-reading a completed call consumes no new execution.
                used = sum(c["version"] == version and c["id"] != call["id"] for c, _, _ in prior)
                _require(used < item["executions"], "outside_task")
                slot = {"execution": used + 1, "executions": item["executions"]}
    ordered = request.get("required_steps")
    if pin := request.get("procedure"):
        _procedure_scope(db, run, request)
        ordered = pin["steps"]
    if ordered is not None:
        prior = _completed(db, run)
        position = next(
            (i for i, (c, _, _) in enumerate(prior) if c["id"] == call["id"]), len(prior)
        )
        if "required_steps" in request:
            ordered = _expand_pages(ordered, prior[:position])
            _require(len(ordered) <= request.get("max_tool_calls", 1), "required_step_limit")
            _require(
                all(ws.observed_step(c["name"], r["result"]) for c, r, _ in prior[:position]),
                "required_step_failed",
            )
        _require(
            position < len(ordered)
            and ordered[position] == {"tool": call["name"], "args": _arguments(call)},
            "outside_task",
        )
    if "task" not in request:
        return slot
    if call["name"] == "read_document":
        allowed = _arguments(call) in request.get("required_reads", [])
    elif call["name"] == "run_command" and isinstance(call.get("args"), dict):
        allowed = any(
            c["argv"] == call["args"].get("argv") for c in request.get("required_checks", [])
        )
    else:
        allowed = False
    _require(allowed, "outside_task")
    for prior, _, _ in _completed(db, run):
        if prior["name"] == call["name"] and _arguments(prior) == _arguments(call):
            _require(prior["id"] == call["id"], "outside_task")


def _lock_members(db, plan_id):
    # Enqueue takes this before the session. A late overage must not miss a
    # new sibling between enumerating active runs and locking their plan.
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (plan_id,))


def _check_session(db, session_id, parallel_plan=None):
    _require(
        not db.execute(
            "SELECT 1 FROM station_transfers WHERE session_id=%s", (session_id,)
        ).fetchone(),
        "conflict",
    )
    # An isolated child session is single-use. Only independent assignments
    # of the same confirmed plan may overlap in their parent.
    conflict = db.execute(
        """SELECT id FROM runs WHERE
           (session_id=%s AND (parent_session IS NOT NULL OR status IN ('queued','running','awaiting_approval')))
           OR (parent_session=%s AND plan_id IS DISTINCT FROM %s AND status IN ('queued','running','awaiting_approval'))
           LIMIT 1""",
        (session_id, session_id, parallel_plan),
    ).fetchone()
    _require(not conflict, "conflict")


def _result_digest(db, run_id):
    # These entries are immutable. Exclude review itself so retries bind the same result.
    rows = db.execute(
        """SELECT id, seq, kind, data FROM events WHERE run_id=%s
           AND kind IN ('run.queued','tool.completed','run.succeeded') ORDER BY seq""",
        (run_id,),
    ).fetchall()
    _require(rows and rows[-1]["kind"] == "run.succeeded", "conflict")
    return _digest(rows)


def _plan_control(db, plan_id):
    row = db.execute(
        """SELECT data FROM events WHERE run_id=%s AND kind='plan.controlled'
           ORDER BY seq DESC LIMIT 1""",
        (plan_id,),
    ).fetchone()
    return row and row["data"]


def _tasks(db, session_id, plan_id):
    """Project one plan from an owner snapshot or under the session lock."""
    original = db.execute(
        """SELECT q.data AS request, s.data->'draft' AS draft, s.seq FROM events s
           JOIN events q USING (run_id) WHERE q.kind='run.queued' AND s.kind='run.succeeded'
           AND s.session_id=%s AND s.run_id=%s AND s.data ? 'draft'""",
        (session_id, plan_id),
    ).fetchone()
    _require(original, "not_found")
    draft, source = original["draft"], original["request"]
    revision = db.execute(
        """SELECT data FROM events WHERE run_id=%s AND kind='plan.confirmed'
           ORDER BY seq DESC LIMIT 1""",
        (plan_id,),
    ).fetchone()
    current = revision["data"] if revision else draft
    newer = db.execute(
        """SELECT 1 FROM events WHERE session_id=%s AND kind='run.succeeded'
           AND data ? 'draft' AND seq>%s LIMIT 1""",
        (session_id, original["seq"]),
    ).fetchone()
    stale = "superseded" if newer else None
    if not stale and source.get("workspace_image"):
        tree = _snapshot(db, session_id, body=False)
        if (tree["version"], tree["digest"]) != (source["input_revision"], source["input_digest"]):
            stale = "workspace_changed"
    control = _plan_control(db, plan_id)
    if control and control["action"] == "cancel":
        stale = "cancelled"
    elif not stale and control and control["action"] == "pause":
        stale = "paused"
    rows = db.execute(
        """SELECT r.id,r.session_id, r.status, q.data->'task' AS assignment, q.data->>'recipient' AS assignee,
                  f.data->>'error' AS error, v.data AS review,
                  p.confirmed_at IS NOT NULL AS paused, p.run_id IS NOT NULL AS pausing
           FROM events q JOIN runs r ON q.run_id=r.id
           LEFT JOIN events v ON v.run_id=r.id AND v.kind='task.reviewed'
           LEFT JOIN events f ON f.run_id=r.id AND f.kind='run.failed'
           LEFT JOIN pauses p ON p.run_id=r.id AND p.resumed_at IS NULL
           WHERE coalesce(r.parent_session,r.session_id)=%s AND q.kind='run.queued' AND r.plan_id=%s""",
        (session_id, plan_id),
    ).fetchall()
    assigned, retries = {}, {}
    for row in rows:
        if prior := row["assignment"].get("retry_of"):
            _require(prior not in retries, "conflict")
            retries[prior] = row
        else:
            assigned[row["assignment"]["id"]] = row
    items = {}
    for task in current["tasks"]:
        label = task["id"]
        missing = [i for i in task["after"] if items[i]["status"] != "accepted"]
        item = items[label] = {**task, "waiting_for": missing}
        if row := assigned.get(label):
            failures = []
            while row["id"] in retries:
                _require(row["status"] == "failed", "conflict")
                failures.append(
                    {"id": row["assignment"]["id"], "run_id": row["id"], "error": row["error"]}
                )
                row = retries.pop(row["id"])
            if failures:
                item.update(failed_attempts=failures, assignment_id=row["assignment"]["id"])
            _require(row["assignment"]["digest"] == current["digest"], "conflict")
            state = row["status"]
            if state == "succeeded":
                digest = _result_digest(db, row["id"])
                item["result_digest"] = digest
                if review := row["review"]:
                    _require(
                        review["digest"] == digest
                        and review.get("plan_digest", current["digest"]) == current["digest"],
                        "conflict",
                    )
                    state = "accepted" if review["accept"] else "rejected"
                else:
                    state = "awaiting_review"
            elif state in ("running", "queued", "awaiting_approval") and row["pausing"]:
                state = "paused" if row["paused"] else "pausing"
            item.update(
                status=state,
                run_id=row["id"],
                session_id=row["session_id"],
                assignee=row["assignee"],
                criterion=row["assignment"]["criterion"],
                error=row["error"],
                review=row["review"],
            )
        else:
            item["status"] = "blocked" if (stale or missing or not revision) else "ready"
    _require(not retries, "conflict")
    if stale == "paused" and any(t["status"] == "pausing" for t in items.values()):
        stale = "pausing"
    cleanup = db.execute(
        """SELECT g.run_id FROM guests g JOIN runs r ON r.id=g.run_id
           WHERE r.plan_id=%s AND g.released_at IS NULL ORDER BY g.run_id""",
        (plan_id,),
    ).fetchall()
    return {
        "control": control,
        "unreleased_guests": [g["run_id"] for g in cleanup],
        "plan_id": plan_id,
        "budget": _budget(db, plan_id),
        "prompt": source["prompt"],
        "draft": draft,
        "revision": revision and current,
        "locked": bool(assigned),
        "digest": current["digest"],
        "inactive": stale,
        "workspace_image": source.get("workspace_image"),
        "tasks": items,
    }


@contextmanager
def _ledger(dsn):
    # One unpooled connection per operation, including the final COMMIT.
    db = None
    committing = False
    try:
        with psycopg.connect(dsn, row_factory=dict_row) as db:
            db.pending_event = None
            db.write_alerted = False
            yield db
            committing = True
    except psycopg.Error:
        if db is None:
            alerts.report("database_unavailable")
        elif not db.write_alerted:
            run_id, event_id = db.pending_event or (None, None)
            fault = "event_commit_unconfirmed" if committing and event_id else "transaction_failed"
            alerts.report(fault, run_id=run_id, event_id=event_id)
        raise


class AdmissionCounts:
    """One API process. Include unsuccessful attempts even after a rollback."""

    def __init__(self):
        self._lock = Lock()
        self._started = time.time()
        self._attempts = 0
        self._outcomes = dict.fromkeys(
            (
                "accepted",
                "replayed",
                "nested",
                "queue_full",
                "tenant_budget",
                "conflict",
                "refused",
                "unconfirmed",
            ),
            0,
        )

    @contextmanager
    def observe(self, nested):
        with self._lock:
            self._attempts += 1
        existing = False

        def replay():
            nonlocal existing
            existing = True

        outcome = "unconfirmed"
        try:
            yield replay
        except StorageError as exc:
            reason = str(exc)
            outcome = reason if reason in ("queue_full", "tenant_budget", "conflict") else "refused"
            raise
        else:
            # A procedure or schedule may still roll back its outer transaction.
            outcome = "nested" if nested else "replayed" if existing else "accepted"
        finally:
            with self._lock:
                self._outcomes[outcome] += 1

    def snapshot(self):
        with self._lock:
            return self._started, self._attempts, self._outcomes.copy()


class Store:
    def __init__(
        self,
        dsn: str,
        *,
        policy: str = "read-v1",
        workspace_image: str | None = None,
        browser: bool = False,
        devices: tuple[desktop.Device, ...] = (),
        cache_partition_key: bytes | None = None,
    ):
        _require(_text(policy))
        self.dsn = dsn
        self.admissions = AdmissionCounts()
        self.policy = policy
        _require(workspace_image is None or IMAGE.fullmatch(workspace_image))
        self.workspace_image = workspace_image
        _require(type(browser) is bool and (not browser or workspace_image))
        self.browser = browser
        self.devices = {(d.tenant, d.user, d.device): d for d in devices}
        _require(
            len(self.devices)
            == len({d.instance for d in devices})
            == len({d.socket for d in devices})
            == len(devices)
        )
        if cache_partition_key is not None:
            _require(
                isinstance(cache_partition_key, bytes) and len(cache_partition_key) >= 32,
                "invalid_cache_partition_key",
            )
        self._cache_partition_key = (
            cache_partition_key if cache_partition_key is not None else os.urandom(32)
        )

    def install_policy(self, rules: authorization.Rules, expected: int) -> int:
        with _ledger(self.dsn) as db:
            db.execute("SET LOCAL search_path TO pg_catalog, polyagent, pg_temp")
            db.execute("SELECT pg_advisory_xact_lock(hashtext('polyagent.policy'))")
            version, _ = authorization.current(db)
            _require(version == expected, "policy_changed")
            db.execute(
                "INSERT INTO model_policies(version,body) VALUES(%s,%s)",
                (version + 1, Jsonb(rules.model_dump())),
            )
            return version + 1

    def inspect_mcp(self, alias, *, identity_only=False, candidates=False):
        with self._transaction("worker") as db:
            version, rules = authorization.current(db)
            _require(rules and alias in rules.mcp, "unknown_server")
            server = rules.mcp[alias]
        result = {"version": version, "server": alias, "identity": server.identity(alias)}
        if identity_only:
            return result

        def authorize():
            with self._transaction("worker") as db:
                current, _ = authorization.current(db)
                if current != version:
                    raise mcp_client.Unavailable("mcp_policy_changed")

        discovery = mcp_client.Discovery(
            alias,
            server,
            mcp_client.credential(alias),
            rules.network,
            authorize,
            connection=lambda: self._mcp_connection(server, version),
        )
        result["candidates" if candidates else "registered"] = discovery.review(
            candidates=candidates
        )
        return result

    def migrate(self) -> None:
        with _ledger(self.dsn) as db:
            db.execute("SELECT pg_advisory_xact_lock(hashtext('polyagent.schema'))")
            db.execute(files(__package__).joinpath("schema.sql").read_text(encoding="utf-8"))
            # A pre-upgrade proposal checked only its individual allowance.
            # Bind each owner before reading any request or writing its events.
            db.execute("SET LOCAL ROLE polyagent_worker")
            db.execute("SET LOCAL search_path TO pg_catalog, polyagent, pg_temp")
            for pending in db.execute(
                """SELECT * FROM runs WHERE plan_id IS NOT NULL
                   AND status='awaiting_approval' FOR UPDATE"""
            ).fetchall():
                _scope(db, (pending["tenant_id"], pending["user_id"]))
                self._recheck_wait(db, pending)

    @contextmanager
    def _transaction(self, role, owner=None, *, snapshot=False):
        with _ledger(self.dsn) as db:
            if owner is not None and role in ("api", "approver"):
                # Unpooled connection. Lock before any repeatable-read snapshot.
                db.execute(
                    "SELECT pg_catalog.pg_advisory_lock_shared(pg_catalog.hashtext('polyagent.owner'),pg_catalog.hashtext(%s))",
                    (_digest(owner),),
                )
                db.commit()
            if snapshot and access.active.get():
                # A repeatable-read snapshot must start AFTER any queued policy
                # writer. This unpooled connection releases the lock on close.
                db.execute(
                    "SELECT pg_catalog.pg_advisory_lock_shared(pg_catalog.hashtext('polyagent.policy'))"
                )
                db.commit()
            db.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier("polyagent_" + role)))
            db.execute("SET LOCAL search_path TO pg_catalog, polyagent, pg_temp")
            if role == "worker":
                db.execute("SET LOCAL app.repair_worker = 'v1'")
            if snapshot:
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            if owner is not None:
                _scope(db, owner)
                _require(access.permitted(db), "policy_access")
            yield db
            if owner is not None and not snapshot:
                _require(access.permitted(db), "policy_access")

    @contextmanager
    def trace_delivery(self, run_id, session_id, version, endpoint):
        """Hold the policy and session classification through a single OTLP attempt."""
        with self._transaction("worker") as db:
            db.execute("SET LOCAL lock_timeout = '1s'")
            run = _unfenced(db, run_id)
            if not run or run["session_id"] != session_id:
                yield False
                return
            current, rules = authorization.current(db)
            if current != version or (rules and rules.collector != endpoint):
                yield False
                return
            if not rules:
                yield True
                return
            db.execute("SELECT id FROM sessions WHERE id=%s FOR SHARE", (session_id,))
            request = _event(db, run, "run.queued")
            subject, labels, _, permissions = authorization.context(
                db, rules, run, request.get("recipient"), request
            )
            yield (
                authorization.matches(subject, request)
                and bool(permissions)
                and all("trace" in rules.classes[c].delivery for c in labels)
            )

    def check(self, *, worker: bool = False, api: bool = True) -> None:
        """Check the roles a command uses: the API's two, the worker's, or all three."""
        roles = (("api", "approver") if api else ()) + (("worker",) if worker else ())
        for role in roles:
            with self._transaction(role) as db:
                db.execute("SELECT stop_id,prior_lease FROM emergency_stops LIMIT 0")
                db.execute("SELECT version,body FROM model_policies LIMIT 0")
                db.execute(
                    "SELECT s.seq, s.opening, s.history_after, s.handling, s.origins, r.status, e.schema_version, a.digest, m.version,m.handling,m.retired "
                    "FROM sessions s, runs r, events e, approvals a, memories m LIMIT 0"
                )
                if role != "approver":
                    db.execute("SELECT withdrawn FROM memory_decisions LIMIT 0")
                    db.execute(
                        "SELECT history_ids,policy_seq,prompt_tokens,completion_tokens,cached_tokens,invalid_detail,response_id_sha256 FROM model_attempts LIMIT 0"
                    )
                if role == "api":
                    db.execute("SELECT proposal FROM memory_changes LIMIT 0")
                    db.execute(
                        "SELECT p.body,t.run_id,r.digest FROM procedures p, procedure_trials t, procedure_reviews r LIMIT 0"
                    )
                    db.execute("SELECT session_id, cursor, receipt FROM station_transfers LIMIT 0")
                    db.execute(
                        "SELECT scope,digest,expires_at,revoked_at FROM result_shares LIMIT 0"
                    )
                    db.execute(
                        "SELECT run_id, session_id, released_at, terminal_until FROM guests LIMIT 0"
                    )
                elif role == "worker":
                    db.execute(
                        "SELECT * FROM guests WHERE registered_at IS NULL AND reading IS NULL LIMIT 0"
                    )
                db.execute("SELECT id,expires_at,retired_at FROM artifacts LIMIT 0")
                if role != "worker":
                    db.execute("SELECT id,expires_at,revoked_at FROM artifact_grants LIMIT 0")
                grants = db.execute(
                    """SELECT to_regclass('polyagent.session_opening') IS NOT NULL AND to_regclass('polyagent.requested_step') IS NOT NULL
                          AND to_regclass('polyagent.input_resolution') IS NOT NULL
                          AND EXISTS (SELECT FROM pg_trigger WHERE tgrelid='polyagent.runs'::regclass
                              AND tgname='enforce_admission' AND tgenabled IN ('O','A')
                              AND tgfoid='polyagent.check_admission()'::regprocedure)
                          AND to_regclass('polyagent.review_outcome') IS NOT NULL
                          AND to_regclass('polyagent.started_call') IS NOT NULL
                          AND to_regclass('polyagent.terminal_action') IS NOT NULL
                          AND to_regclass('polyagent.cell_result') IS NOT NULL
                          AND to_regclass('polyagent.command_handoff') IS NOT NULL
                          AND to_regclass('polyagent.plan_task') IS NOT NULL
                          AND to_regclass('polyagent.plan_control') IS NOT NULL
                          AND to_regclass('polyagent.plan_revision') IS NOT NULL
                          AND to_regclass('polyagent.task_review') IS NOT NULL
                          AND to_regclass('polyagent.plan_members') IS NOT NULL
                          AND to_regclass('polyagent.submitted_request') IS NOT NULL
                          AND to_regclass('polyagent.assigned_label') IS NOT NULL
                          AND to_regclass('polyagent.model_attempts_response_id') IS NOT NULL
                          AND (current_user<>'polyagent_api' OR
                            (has_table_privilege('procedures','INSERT') AND has_table_privilege('procedure_trials','INSERT')))
                          AND (current_user<>'polyagent_approver' OR has_table_privilege('procedure_reviews','INSERT'))
                          AND (current_user<>'polyagent_worker' OR
                               (has_column_privilege('runs','followup','UPDATE') AND has_column_privilege('guests','reading','UPDATE')))
                          AND (current_user='polyagent_api' OR
                               has_column_privilege('runs','background_approval','UPDATE'))
                          AND has_table_privilege(to_regclass('pauses'),'SELECT')
                          AND (current_user='polyagent_approver' OR
                            has_column_privilege(to_regclass('pauses'),'confirmed_at','UPDATE'))
                          AND (current_user<>'polyagent_api' OR
                            (has_table_privilege(to_regclass('pauses'),'INSERT')
                              AND has_column_privilege(to_regclass('pauses'),'resumed_at','UPDATE')))
                          AND has_column_privilege('runs','workspace_image','SELECT')
                          AND has_column_privilege('runs','browser','SELECT')
                          AND has_column_privilege('runs','desktop_binding','SELECT')
                          AND has_column_privilege('workspace_revisions','digest','SELECT')
                          AND EXISTS (SELECT 1 FROM pg_attribute
                                      WHERE attrelid='workspace_revisions'::regclass
                                        AND attname='git_source' AND NOT attisdropped)
                          AND (current_user='polyagent_approver' OR (
                            has_table_privilege('workspace_revisions','SELECT')
                            AND has_table_privilege('workspace_revisions','INSERT')))
                          AND CASE WHEN current_user='polyagent_approver'
                              THEN has_table_privilege(to_regclass('submissions'),'INSERT')
                                  AND has_column_privilege(to_regclass('submissions'),'receipt','UPDATE')
                                  AND has_table_privilege(to_regclass('previews'),'INSERT')
                                  AND has_table_privilege('approvals','INSERT')
                              ELSE has_table_privilege(to_regclass('previews'),'SELECT')
                                  AND has_column_privilege(to_regclass('previews'),'body','UPDATE')
                              END
                          AND has_column_privilege(to_regclass('visual_inputs'),'run_id','SELECT')
                          AND has_column_privilege(to_regclass('visual_inputs'),'pixels','UPDATE')
                          AND has_table_privilege('events', 'INSERT')
                          AND has_column_privilege('sessions','seq','UPDATE')
                          AND has_column_privilege('runs','status','UPDATE')
                          AND CASE current_user
                              WHEN 'polyagent_api' THEN has_table_privilege('sessions','INSERT')
                                  AND has_table_privilege(to_regclass('visual_inputs'),'INSERT')
                                  AND has_table_privilege(to_regclass('speech_turns'),'SELECT')
                                  AND has_table_privilege(to_regclass('speech_turns'),'INSERT')
                                  AND has_column_privilege(to_regclass('speech_turns'),'playback','UPDATE')
                                  AND has_table_privilege(to_regclass('delivery_receipts'),'SELECT')
                                  AND has_table_privilege(to_regclass('delivery_receipts'),'INSERT')
                                  AND has_table_privilege(to_regclass('workspace_branches'),'SELECT')
                                  AND has_table_privilege(to_regclass('workspace_branches'),'INSERT')
                                  AND has_table_privilege('runs','INSERT')
                                  AND has_table_privilege('memories','INSERT')
                              WHEN 'polyagent_worker' THEN has_table_privilege('approvals','INSERT')
                                  AND has_column_privilege('runs','generation','UPDATE')
                                  AND has_column_privilege('runs','approval_until','UPDATE')
                                  AND has_column_privilege('runs','deadline','UPDATE')
                                  AND has_table_privilege('guests','INSERT')
                                  AND has_column_privilege('guests','released_at','UPDATE')
                                  AND has_column_privilege('guests','last_check','UPDATE')
                                  AND has_column_privilege('guests','terminal_until','UPDATE')
                                  AND has_column_privilege(to_regclass('visual_inputs'),'pixels','SELECT')
                                  AND has_table_privilege('model_attempts','INSERT')
                                  AND has_column_privilege('model_attempts','tokens','UPDATE')
                                  AND has_column_privilege('model_attempts','prompt_tokens','UPDATE')
                                  AND has_column_privilege('model_attempts','completion_tokens','UPDATE')
                                  AND has_column_privilege('model_attempts','cached_tokens','UPDATE')
                                  AND has_column_privilege('model_attempts','invalid_detail','UPDATE')
                                  AND has_column_privilege('model_attempts','response_id_sha256','UPDATE')
                              ELSE true
                          END AS ready"""
                ).fetchone()
                _require(grants["ready"], "conflict")

    def create_session(self, owner: Owner) -> str:
        with self._transaction("api", owner) as db:
            return db.execute(
                "INSERT INTO sessions(tenant_id, user_id) VALUES (%s,%s) RETURNING id", owner
            ).fetchone()["id"]

    def workspace(self, owner, session_id, version=None):
        _require(self.workspace_image, "workspace_disabled")
        _require(version is None or type(version) is int and 0 <= version < 2**63)
        with self._transaction("api", owner) as db:
            row = db.execute("SELECT id FROM sessions WHERE id=%s", (session_id,)).fetchone()
            _require(row, "not_found")
            result = _snapshot(db, session_id, version)
            _require(access.permitted(db, content=result, workspace=True), "policy_access")
            return result

    def workspace_diff(self, owner, session_id, base, target):
        _require(type(base) is int and type(target) is int and base > 0 and target > 0)
        before = self.workspace(owner, session_id, base)
        after = self.workspace(owner, session_id, target)
        changes = ws.compare(before.pop("files"), after.pop("files"))
        return {"base": before, "target": after, "changes": changes}

    def session_runs(
        self,
        owner: Owner,
        session_id: str,
        *,
        active_only: bool = False,
        before: int | None = None,
        limit: int = 20,
    ) -> dict:
        """List runs in one session from newest to oldest without exposing payloads."""
        _require(type(active_only) is bool)
        _require(before is None or type(before) is int and 0 < before < 2**63)
        _require(type(limit) is int and 1 <= limit <= 100)
        with self._transaction("api", owner, snapshot=True) as db:
            _require(
                db.execute("SELECT 1 FROM sessions WHERE id=%s", (session_id,)).fetchone(),
                "not_found",
            )
            rows = db.execute(
                """SELECT r.*, q.seq, q.data AS request,
                          d.event_id AS receipt_event_id, d.received_at AS receipt_received_at
                   FROM runs r
                   JOIN events q ON q.run_id=r.id AND q.kind='run.queued'
                   LEFT JOIN delivery_receipts d ON d.run_id=r.id
                   WHERE r.session_id=%s
                     AND (NOT %s OR r.status IN ('queued','running','awaiting_approval'))
                     AND (%s::bigint IS NULL OR q.seq<%s)
                   ORDER BY q.seq DESC LIMIT %s""",
                (session_id, active_only, before, before, limit + 1),
            ).fetchall()
            items = []
            for run in rows[:limit]:
                status = run["status"]
                if status in ("queued", "running", "awaiting_approval") and (
                    pause := _pause(db, run)
                ):
                    status = "paused" if pause["confirmed_at"] else "pausing"
                approval = _approval(db, run) if run["status"] == "awaiting_approval" else None
                pending_approval = None
                if approval:
                    if run["mcp_poll_at"]:
                        outstanding = _outstanding(db, run["id"])
                        interaction = _interaction(db, run, outstanding)
                        if status == "awaiting_approval":
                            status = (
                                "awaiting_mcp_release"
                                if "sample" in interaction
                                else "awaiting_mcp_review"
                                if "answer" in interaction
                                else "awaiting_mcp_input"
                            )
                    elif approval["effect"] == "input":
                        if status == "awaiting_approval":
                            status = "awaiting_input"
                    else:
                        pending_approval = {
                            "id": approval["id"],
                            "digest": approval["digest"],
                            "step": approval["step"],
                            "tool": approval["call"]["name"],
                            "version": approval["call"].get("version"),
                            "expires_at": approval["expires_at"],
                            **({"origin": approval["origin"]} if "origin" in approval else {}),
                        }
                recipient = run["request"].get("recipient")
                receipt = (
                    {
                        "event_id": run["receipt_event_id"],
                        "received_at": run["receipt_received_at"].isoformat(),
                    }
                    if run["receipt_event_id"] is not None
                    else None
                )
                items.append(
                    {
                        "id": run["id"],
                        "session_id": run["session_id"],
                        "seq": run["seq"],
                        "status": status,
                        "mode": run["mode"],
                        "created_at": run["created_at"].isoformat(),
                        "workspace_revision": run["request"].get("input_revision"),
                        "delivery": {"recipient": recipient, "receipt": receipt}
                        if recipient
                        else None,
                        "pending_approval": pending_approval,
                    }
                )
            workspace_snap = _snapshot(db, session_id, body=True) if self.workspace_image else None
            has_workspace = bool(workspace_snap and workspace_snap["version"])
            _require(
                access.permitted(
                    db,
                    sessions=[session_id],
                    content=[items, workspace_snap if has_workspace else None],
                    workspace=has_workspace,
                ),
                "policy_access",
            )
            return {
                "items": items,
                "next": items[-1]["seq"] if len(rows) > limit else None,
            }

    def put_workspace(self, owner, session_id, tree, version, source: GitSource | None = None):
        _require(self.workspace_image, "workspace_disabled")
        _require(type(version) is int and 0 <= version < 2**63 - 1)
        _validate_upload(tree, source)
        with self._transaction("api", owner) as db:
            row = db.execute(
                "SELECT id FROM sessions WHERE id=%s FOR UPDATE", (session_id,)
            ).fetchone()
            _require(row, "not_found")
            prior = _snapshot(db, session_id, body=True)
            _, rules = authorization.current(db)
            if rules:
                labels, sources = authorization.provenance(db, rules, session_id)
                if actor := access.active.get():
                    labels.add(rules.subject(actor.owner, actor.actor).initial)
                proposed = {"files": tree, "version": version + 1, "digest": _digest(tree)}
                if source is not None:
                    proposed["git_source"] = source.model_dump()
                extra = labels | {rules.workspace} | rules.classify([prior, proposed])
                _require(
                    access.permitted(
                        db,
                        extra=extra,
                        workspace=True,
                    ),
                    "policy_access",
                )
            _check_session(db, session_id)
            _require(prior["version"] == version, "conflict")
            if rules:
                authorization.remember(
                    db,
                    session_id,
                    extra,
                    sources | {"@workspace"},
                )
            return _publish(db, owner, session_id, tree, version, source)

    def _branch_points(self, db, run, after, limit):
        """Offer only committed workspace boundaries, never a pending command."""
        _require(self.workspace_image, "workspace_disabled")
        request = _event(db, run, "run.queued")
        _require(run["workspace_image"] and "input_revision" in request, "not_found")
        _require(
            _digest(request) == run["request_digest"]
            and request["workspace_image"] == run["workspace_image"],
            "conflict",
        )
        revisions = [(0, request["input_revision"], request["input_digest"])]
        _workspace_chain(db, run, request, revisions=revisions)
        outstanding = _outstanding(db, run["id"])
        rows = db.execute(
            """SELECT id,seq,kind,generation FROM events WHERE run_id=%s
                AND kind IN ('run.queued','tool.completed','run.paused','run.succeeded',
                             'run.failed','run.cancelled','approval.rejected','approval.expired')
                AND seq>%s ORDER BY seq LIMIT %s""",
            (run["id"], after, limit),
        ).fetchall()
        points = []
        for row in rows:
            _, version, digest = next(item for item in reversed(revisions) if item[0] <= row["seq"])
            points.append(
                {
                    "event_id": row["id"],
                    "cursor": row["seq"],
                    "kind": row["kind"],
                    "generation": row["generation"],
                    "version": version,
                    "digest": digest,
                    "image": run["workspace_image"],
                    "unconfirmed_call": outstanding and outstanding["call_id"],
                }
            )
        return points

    def branch_points(self, owner, run_id, after=0, limit=20):
        _require(
            type(after) is int and 0 <= after < 2**63 and type(limit) is int and 1 <= limit <= 32
        )
        with self._observe_run(owner, run_id) as (db, run):
            return self._branch_points(db, run, after, limit)

    def branch_origin(self, owner, session_id):
        with self._transaction("api", owner) as db:
            origin = db.execute(
                """SELECT session_id, source_run, source_session, actor, checkpoint
                   FROM workspace_branches WHERE session_id=%s""",
                (session_id,),
            ).fetchone()
            _require(origin, "not_found")
            _require(access.permitted(db, sessions=[origin["source_session"]]), "policy_access")
            return origin

    def branch(self, owner, run_id, key, point, by):
        _require(_text(key) and len(key) <= 128)
        with self._transaction("api", owner) as db:
            run = _run(db, run_id)
            old = db.execute(
                """SELECT session_id, source_run, source_session, actor, checkpoint
                   FROM workspace_branches WHERE source_run=%s AND request_key=%s""",
                (run_id, key),
            ).fetchone()
            if old:
                _require(access.permitted(db, sessions=[old["session_id"]]), "policy_access")
                _require(old["actor"] == by and old["checkpoint"] == point, "conflict")
                return old
            _require(
                self.workspace_image and run["workspace_image"] == self.workspace_image, "conflict"
            )
            _require(self._branch_points(db, run, point["cursor"] - 1, 1) == [point], "conflict")
            _require(
                not db.execute(
                    "SELECT 1 FROM station_transfers WHERE session_id=%s", (run["session_id"],)
                ).fetchone(),
                "conflict",
            )
            source = _snapshot(db, run["session_id"], point["version"])
            _require(source["digest"] == point["digest"], "conflict")
            _require(
                not db.execute(
                    "SELECT 1 FROM guests WHERE run_id=%s AND released_at IS NULL", (run_id,)
                ).fetchone(),
                "guest_cleanup_pending",
            )
            session = db.execute(
                "INSERT INTO sessions(tenant_id,user_id) VALUES (%s,%s) RETURNING id", owner
            ).fetchone()["id"]
            try:
                ws.validate(source["files"])
                provenance = (
                    GitSource.model_validate(source["git_source"])
                    if source.get("git_source")
                    else None
                )
                if provenance:
                    provenance.check(source["files"])
            except (ws.WorkspaceError, SnapshotError, ValidationError):
                raise StorageError("conflict") from None
            _require(access.permitted(db, content=source, workspace=True), "policy_access")
            authorization.inherit(db, run["session_id"], session)
            _publish(db, owner, session, source["files"], 0, provenance)
            return db.execute(
                """INSERT INTO workspace_branches
                    (session_id,tenant_id,user_id,source_session,source_run,source_event,
                    request_key,actor,checkpoint)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                    RETURNING session_id, source_run, source_session, actor, checkpoint""",
                (
                    session,
                    *owner,
                    run["session_id"],
                    run_id,
                    point["event_id"],
                    key,
                    by,
                    Jsonb(point),
                ),
            ).fetchone()

    def put_memory(self, owner: Owner, path: str, content: str, version: int) -> int:
        _path(path)
        _require(type(version) is int and 0 <= version < 2**63 - 1)
        _require(isinstance(content, str) and len(content) <= 8192 and "\x00" not in content)
        _require(not ws.SECRET.search(content))
        with self._transaction("api", owner) as db:
            _, rules = authorization.current(db)
            labels = set()
            if rules:
                _require(path in rules.documents, "policy_source")
                labels = rules.document_labels(path) | rules.classify([path, content])
                actor = access.active.get()
                if actor:
                    labels.add(rules.subject(actor.owner, actor.actor).initial)
                prior = db.execute(
                    "SELECT content,handling FROM memories WHERE path=%s AND version=%s",
                    (path, version),
                ).fetchone()
                # READ COMMITTED can see a concurrent insert in the next statement.
                # Never replace a positive revision we did not inspect.
                _require(not version or prior, "conflict")
                _require(
                    access.permitted(
                        db,
                        extra=labels | (set(prior["handling"]) if prior else set()),
                        content=prior and prior["content"],
                    ),
                    "policy_access",
                )
            _memory_lock(db, owner, write=True)
            # The upload endpoint may not supersede a reviewed change, even
            # if the latest revision is a retirement.
            _require(
                not db.execute(
                    "SELECT 1 FROM memories WHERE path=%s AND version=%s AND change_id IS NOT NULL",
                    (path, version),
                ).fetchone(),
                "conflict",
            )
            # Keep the expected version check after acquiring the lock.
            row = db.execute(
                """INSERT INTO memories
                       (tenant_id, user_id, path, content, content_hash, policy_version, handling, author, version)
                   SELECT %s,%s,%s,%s,%s,%s,%s::text[],%s,coalesce(max(version),0)+1
                   FROM memories WHERE path=%s HAVING coalesce(max(version),0)=%s
                   ON CONFLICT DO NOTHING RETURNING version""",
                (
                    *owner,
                    path,
                    content,
                    sha256(content.encode()).hexdigest(),
                    self.policy,
                    sorted(labels),
                    access.active.get().actor if access.active.get() else None,
                    path,
                    version,
                ),
            ).fetchone()
            _require(row, "conflict")
            return row["version"]

    def memory_index(self, owner, actor, page: MemoryPage):
        with self._transaction("api", owner) as db:
            _memory_lock(db, owner)
            _, rules = authorization.current(db)
            result, _ = _memory_page(db, rules, owner, actor, page)
            _require(access.permitted(db, content=result), "policy_access")
            return result

    def citations(self, owner, run_id):
        with self._transaction("api", owner) as db:
            _memory_lock(db, owner)
            run = db.execute("SELECT * FROM runs WHERE id=%s", (run_id,)).fetchone()
            _require(run, "not_found")
            request = _event(db, run, "run.queued")
            answer = _event(db, run, "run.succeeded")
            _require(answer and request.get("memory", {}).get("search"), "not_found")
            stored = request["memory_index"]
            version, rules = authorization.current(db)
            _require(version == stored["policy"], "policy_changed")
            page, labels = _memory_page(
                db, rules, owner, request["recipient"], MemoryPage.model_validate(request["memory"])
            )
            _require(stored == {"policy": version, **page}, "memory_changed")
            _require(access.permitted(db, extra=labels, content=answer), "policy_access")
            receipts = {
                (call["path"], call["version"]): receipt["result"]
                for call, receipt, _ in _completed(db, run)
                if call["name"] == "read_document"
            }
            result = retrieval.citations(answer["result"], page["items"], receipts)
            unavailable = authorization.unavailable(db, rules)
            _require(not any(i["path"] in unavailable for i in page["items"]), "memory_changed")
            _require(access.permitted(db, content=result), "policy_access")
            return {"citations": result}

    def read_memory(self, owner: Owner, path: str) -> dict:
        with self._transaction("api", owner) as db:
            result = _document(db, path, body=True)
            _, rules = authorization.current(db)
            if rules:
                _require(path not in authorization.unavailable(db, rules), "not_found")
                labels = _memory_labels(db, path, result["version"]) | rules.classify(
                    result["content"]
                )
                _require(access.permitted(db, extra=labels), "policy_access")
            return result

    def _append(self, db, run, kind, data):
        if kind in ("approval.requested", "input.requested") and "authority" in data:
            authorization.remember(db, run["session_id"], set(data["authority"]["labels"]))
        if kind in (
            "tool.completed",
            "run.succeeded",
            "answer.deferred",
            "input.answered",
            "task.reviewed",
            "plan.confirmed",
            "terminal.input",
            "terminal.cell",
            "terminal.output",
        ):
            _, rules = authorization.current(db)
            if rules:
                labels, origins = authorization.provenance(db, rules, run["session_id"])
                labels.update(rules.classify(data))
                if actor := access.active.get():
                    labels.add(rules.subject(actor.owner, actor.actor).initial)
                if kind in ("tool.completed", "terminal.output", "terminal.cell"):
                    proposal = _approval(db, run)
                    evidence = proposal.get("authority")
                    if evidence:
                        labels.update(evidence["labels"])
                        labels.update(evidence["results"])
                        call = proposal["call"]
                        origins.add(call["name"])
                        if call["name"] == "read_document":
                            origins.add(call["path"])
                    else:
                        labels.add(rules.legacy)
                        origins.add("@legacy")
                authorization.remember(db, run["session_id"], labels, origins)
        event_id = uuid4()
        try:
            return self._insert_event(db, run, kind, data, event_id)
        except Exception as exc:
            if kind == "run.queued" and isinstance(exc, psycopg.Error) and exc.sqlstate == "PA002":
                raise StorageError("tenant_budget") from None
            # A caller can translate an insert failure into a public refusal.
            db.write_alerted = True
            alerts.report("event_write_failed", run_id=run["id"], event_id=event_id)
            raise

    def _insert_event(self, db, run, kind, data, event_id):
        # Compare the session cursor with the actual log, even on the first
        # event of a new run. A failed insert also rolls back this increment.
        row = db.execute(
            """UPDATE sessions s SET seq=seq+1 WHERE id=%s AND seq=(
                   SELECT coalesce(max(e.seq),0) FROM events e WHERE e.session_id=s.id
               ) RETURNING seq""",
            (run["session_id"],),
        ).fetchone()
        _require(row, "conflict")
        if kind in (
            "plan.confirmed",
            "plan.controlled",
            "task.reviewed",
            "input.answered",
            "mcp.answer",
            "mcp.decision",
            "mcp.release",
            "terminal.input",
            "preview.granted",
            "preview.revoked",
        ):
            # Lock and read as the API, then require the approval role for the write.
            db.execute("SET LOCAL ROLE polyagent_approver")
        inserted = db.execute(
            """INSERT INTO events
                   (id, session_id, tenant_id, user_id, run_id, seq, generation, actor,
                    policy_version, kind, data)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                str(event_id),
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

        _require(inserted.rowcount == 1, "conflict")
        db.pending_event = (run["id"], event_id)
        return row["seq"]

    def tasks(self, owner, plan_id):
        with self._observe_run(owner, plan_id) as (db, run):
            result = _tasks(db, run["session_id"], plan_id)
            _require(access.permitted(db, content=result), "policy_access")
            return result

    def confirm_plan(self, owner, plan_id, revision: PlanRevision, by):
        """Serialize replacement and first assignment on the session."""
        _require(isinstance(revision, PlanRevision) and _text(by))
        with self._transaction("api", owner) as db:
            # Assignment holds the session while inserting a child that
            # references this completed run. Never lock the plan ahead of it.
            run = db.execute(
                """SELECT r.* FROM runs r JOIN sessions s ON r.session_id=s.id
                   WHERE r.id=%s AND r.status='succeeded' FOR UPDATE OF s""",
                (plan_id,),
            ).fetchone()
            _require(run, "not_found")
            decision = {**revision.model_dump(exclude_none=True), "by": by, "basis": "approve_flag"}
            digest = _digest([plan_id, decision])
            if previous := db.execute(
                """SELECT data FROM events WHERE run_id=%s AND kind='plan.confirmed'
                   AND data->>'base'=%s""",
                (plan_id, revision.base),
            ).fetchone():
                _require(previous["data"]["digest"] == digest, "conflict")
                _require(access.permitted(db, content=previous["data"]), "policy_access")
                return previous["data"]
            board = _tasks(db, run["session_id"], plan_id)
            _require(
                not board["inactive"] and not board["locked"] and board["digest"] == revision.base,
                "conflict",
            )
            _require(revision.acknowledges(board["draft"]), "invalid_task")
            if current := board["revision"]:
                _require(current["requirements"] == revision.requirements, "conflict")
            before = {t["id"]: t for t in (current or board["draft"])["tasks"]}
            after = {t["id"]: t for t in decision["tasks"]}
            changed = sorted(
                k for k in before.keys() | after.keys() if before.get(k) != after.get(k)
            )
            _require(changed, "conflict")
            data = {**decision, "digest": digest, "changed": changed}
            self._append(db, {**run, "worker": by}, "plan.confirmed", data)
            return data

    def control_plan(self, owner, plan_id, command: PlanControl, by):
        """Fence new assignments and control all active members in one commit."""
        _require(isinstance(command, PlanControl) and _text(by))
        decision = {**command.model_dump(), "by": by, "basis": "approve_flag"}
        with self._transaction("api", owner) as db:
            _lock_members(db, plan_id)
            if previous := db.execute(
                """SELECT data FROM events WHERE run_id=%s AND kind='plan.controlled'
                   AND data->>'action'=%s AND data->>'id'=%s""",
                (plan_id, command.action, command.id),
            ).fetchone():
                data = previous["data"]
                _require(all(data[k] == v for k, v in decision.items()), "conflict")
                return data
            children = db.execute(
                """SELECT * FROM runs WHERE plan_id=%s AND status IN
                   ('queued','running','awaiting_approval') ORDER BY id FOR UPDATE""",
                (plan_id,),
            ).fetchall()
            plan = db.execute(
                """SELECT r.* FROM runs r JOIN sessions s ON r.session_id=s.id
                   WHERE r.id=%s AND r.status='succeeded' FOR UPDATE OF s""",
                (plan_id,),
            ).fetchone()
            _require(plan, "not_found")
            board = _tasks(db, plan["session_id"], plan_id)
            _require(
                board["revision"]
                and board["digest"] == command.digest
                and board["inactive"] in (None, "paused", "pausing")
                and any(t["status"] != "accepted" for t in board["tasks"].values()),
                "conflict",
            )
            prior = board["control"]
            if command.action == "pause":
                _require(not board["inactive"], "conflict")
            elif command.action == "resume":
                _require(board["inactive"] == "paused" and prior["id"] == command.id, "conflict")
            changed = []
            for child in children:
                if command.action == "cancel":
                    _release(db, child, "cancelled")
                    self._append(
                        db, {**child, "worker": by}, "run.cancelled", {"plan_control": command.id}
                    )
                elif command.action == "pause":
                    if _pause(db, child):
                        continue
                    self._pause_run(db, child, command.id, by)
                else:
                    if child["id"] not in prior["children"]:
                        continue
                    self._resume_run(db, child, command.id, by)
                changed.append(child["id"])
            data = {**decision, "children": changed}
            self._append(db, {**plan, "worker": by}, "plan.controlled", data)
            return data

    def review_task(self, owner, run_id, digest, accept, by, *, summary=None):
        """Record the exact output seen by an authorized reviewer, once."""
        _require(type(accept) is bool and _text(by))
        with self._transaction("api", owner) as db:
            run = _run(db, run_id)
            task = _event(db, run, "run.queued").get("task")
            _require(task and run["status"] == "succeeded", "conflict")
            data = {"digest": digest, "accept": accept, "by": by, "basis": "approve_flag"}
            if summary is not None:
                _require(
                    accept
                    and _text(summary)
                    and len(summary) <= 256
                    and summary.isprintable()
                    and not ws.SECRET.search(summary),
                    "invalid_summary",
                )
                data["summary"] = summary
            if previous := _event(db, run, "task.reviewed"):
                # Reviews recorded before plan confirmation lacked a version field.
                _require(previous in (data, {**data, "plan_digest": task["digest"]}), "conflict")
                return
            parent = run["parent_session"] or run["session_id"]
            db.execute("SELECT id FROM sessions WHERE id=%s FOR UPDATE", (parent,))
            board = _tasks(db, parent, task["plan_id"])
            entry = next((t for t in board["tasks"].values() if t.get("run_id") == run_id), None)
            _require(entry, "conflict")
            duty = entry.get("delegation")
            if duty:
                _require(by == duty["reviewer"], "role_mismatch")
            _require((summary is not None) == bool(duty and accept), "invalid_summary")
            _require(
                not board["inactive"]
                and entry["status"] == "awaiting_review"
                and entry["result_digest"] == digest
                and entry["run_id"] == run_id,
                "conflict",
            )
            self._append(
                db, {**run, "worker": by}, "task.reviewed", {**data, "plan_digest": task["digest"]}
            )

    def enqueue(
        self,
        owner: Owner,
        session_id: str | None,
        key: str,
        prompt: str,
        mode: str,
        *,
        recipient: str | None = None,
        channel: dict | None = None,
        frame_data: bytes | None = None,
        admission=None,
        scheduled_labels: tuple[str, ...] = (),
        arrival: dict | None = None,
        arrival_sources: set[str] | None = None,
        workstation: dict | None = None,
        initial_files: dict[str, str] | None = None,
        git_source: GitSource | None = None,
        mcp: str | None = None,
        mcp_roots: mcp_client.Roots | None = None,
        mcp_sampling: str | None = None,
        procedure: dict | None = None,
        partial_output: bool = False,
        memory: MemoryPage | None = None,
        checkpoint: continuity.Continuity | None = None,
        planning: bool = False,
        task: Assignment | None = None,
        eligible: frozenset[str] = frozenset(),
        max_tool_calls: int = 1,
        workspace: bool = False,
        browser: bool = False,
        browser_interactions: bool = False,
        browser_collection: bool = False,
        browser_upload: bool = False,
        desktop_name: str | None = None,
        allow_questions: bool = False,
        repair: ws.Repair | None = None,
        required_steps: list[ws.RequiredStep] | None = None,
        required_checks: list[ws.Check] | None = None,
        required_reads: list[dict] | None = None,
        exact_result: ExactResult | None = None,
        limits: Limits = DEFAULT_LIMITS,
    ) -> str:
        _require(_text(key) and len(key) <= 256 and _text(prompt) and mode in MODES)
        request = {"prompt": prompt, "mode": mode}
        opening = session_id is None
        if channel is not None:
            _require(
                opening
                and mode == "agent"
                and (
                    (access.active.get() and access.active.get().channel)
                    or (admission is not None and scheduled_labels and "schedule" in channel)
                ),
                "policy_access",
            )
            request["channel"] = channel
        if arrival is not None:
            _require(opening and workspace and mode == "agent" and workstation is None)
            request["arrival"] = arrival
        if workstation is not None:
            _require(opening and workspace and mode == "agent")
            request["workstation"] = workstation
        if opening:
            _require(recipient and task is None and workspace == (initial_files is not None))
            _require(git_source is None or workspace)
            if initial_files is not None:
                _validate_upload(initial_files, git_source)
            request["submission"] = _digest(
                [recipient, key, initial_files, git_source.model_dump() if git_source else None]
            )
        else:
            _require(initial_files is None and git_source is None)
        if mcp is not None:
            _require(
                _text(mcp)
                and mode == "agent"
                and recipient
                and not (task or planning or desktop_name or channel or arrival or workstation),
                "policy_tool",
            )
            request["mcp"] = mcp
        if procedure is not None:
            _require(opening and mode == "agent" and admission is not None and not required_checks)
            request["procedure"] = procedure
            if procedure["checks"]:
                request["required_checks"] = procedure["checks"]
        if mcp_sampling is not None:
            _require(
                _text(mcp_sampling)
                and mcp
                and allow_questions
                and not (workspace or partial_output or memory or checkpoint),
                "policy_tool",
            )
            request["mcp_sampling"] = mcp_sampling
        if mcp_roots is not None:
            _require(
                isinstance(mcp_roots, mcp_client.Roots) and mcp and workspace and allow_questions,
                "policy_tool",
            )
            request["mcp_roots"] = mcp_roots.model_dump()
        if checkpoint is not None:
            _require(
                mode == "agent"
                and recipient
                and isinstance(checkpoint, continuity.Continuity)
                and not (
                    opening or task or planning or channel or desktop_name or arrival or workstation
                )
            )
            request["continuity"] = checkpoint.model_dump()
        if memory is not None:
            _require(
                mode == "agent"
                and recipient
                and isinstance(memory, MemoryPage)
                and not (task or channel or desktop_name or arrival or workstation)
            )
            request["memory"] = memory.model_dump()
        if partial_output:
            _require(
                partial_output is True
                and recipient
                and mode in ("agent", "local")
                and not (task or planning or channel)
            )
            request["partial_output"] = True
        _require(type(planning) is bool)
        if planning:
            _require(mode == "agent" and not required_checks, "invalid_plan_request")
            request["planning"] = True
        if recipient is not None:
            _require(_text(recipient) and len(recipient) <= 64)
            request["recipient"] = recipient
        _require(type(max_tool_calls) is int and 1 <= max_tool_calls <= MAX_TOOL_CALLS)
        _require(type(allow_questions) is bool)
        if allow_questions:
            _require(mode == "agent" and recipient, "questions_disabled")
            request["allow_questions"] = True
        _require(type(workspace) is bool)
        if workspace:
            _require(mode == "agent" and self.workspace_image, "workspace_disabled")
            request["workspace_image"] = self.workspace_image
        _require(type(browser) is bool)
        if browser:
            _require(
                self.browser and workspace and not planning and task is None, "browser_disabled"
            )
            request["browser"] = True
        _require(type(browser_upload) is bool)
        if browser_upload:
            _require(browser, "browser_disabled")
            request["browser_upload"] = True
        _require(type(browser_collection) is bool)
        if browser_collection:
            _require(browser, "browser_disabled")
            request["browser_collection"] = True
        _require(type(browser_interactions) is bool)
        if browser_interactions:
            _require(browser and max_tool_calls >= 2, "browser_disabled")
            request["browser_interactions"] = True
        if desktop_name is not None:
            _require(
                mode == "agent"
                and not (
                    workspace
                    or planning
                    or task
                    or allow_questions
                    or required_reads
                    or required_checks
                ),
                "desktop_disabled",
            )
            device = self.devices.get((*owner, desktop_name))
            _require(device and device.requester == recipient, "desktop_disabled")
            request["desktop"] = device.scope()
        if max_tool_calls != 1:
            _require(mode == "agent")
            request["max_tool_calls"] = max_tool_calls
        if exact_result is not None:
            _require(
                mode == "agent"
                and recipient
                and max_tool_calls == 1
                and workspace == isinstance(exact_result, ExactOutput)
                and not (workspace and (opening or required_checks or allow_questions or browser))
                and not (
                    planning
                    or task
                    or channel
                    or procedure
                    or partial_output
                    or checkpoint
                    or memory
                    or desktop_name
                ),
                "invalid_exact_result",
            )
            required_reads = _exact_reads(exact_result, request, required_reads)
            request["exact_result"] = exact_result.model_dump()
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
        _require(required_checks is None or type(required_checks) is list)
        if required_checks:
            _require(workspace and all(isinstance(check, ws.Check) for check in required_checks))
            _require(len({tuple(c.argv) for c in required_checks}) == len(required_checks))
            try:
                request["required_checks"] = [c.requirement() for c in required_checks]
            except (ws.WorkspaceError, ExecutionError):
                raise StorageError("invalid_check") from None
            items = request["required_checks"]
            _require(
                sum(c.get("executions", 1) for c in items) + len(required_reads or [])
                <= max_tool_calls
            )
            if any("executions" in c for c in items):
                _require(repair is None and task is None, "invalid_check")
        if repair is not None:
            _require(
                isinstance(repair, ws.Repair)
                and recipient
                and not (channel or workstation or arrival or memory or checkpoint)
                and workspace
                and len(required_checks or []) == 1
                and max_tool_calls >= 4
                and not (
                    task
                    or planning
                    or procedure
                    or required_reads
                    or exact_result
                    or mcp
                    or browser
                    or allow_questions
                    or partial_output
                )
                and not required_checks[0].expected_artifact_sha256,
                "invalid_check",
            )
            try:
                request["repair"] = repair.requirement(required_checks[0])
            except ws.WorkspaceError:
                raise StorageError("invalid_check") from None
        if task is not None:
            _require(
                isinstance(task, Assignment)
                and mode == "agent"
                and recipient
                and not planning
                and not allow_questions
                and len(required_checks or []) + len(required_reads or []) == max_tool_calls,
                "invalid_task",
            )
            request["task"] = task.model_dump(exclude_none=True)
        if required_steps:
            _require(
                workspace
                and recipient
                and len(required_steps) <= max_tool_calls
                and (
                    len(required_steps) == max_tool_calls
                    or any(isinstance(s, ws.PagedStep) and s.all_pages for s in required_steps)
                )
                and (not planning or all(s.tool in OBSERVATIONS for s in required_steps))
                and not (
                    procedure
                    or repair
                    or task
                    or required_reads
                    or exact_result
                    or mcp
                    or channel
                    or allow_questions
                    or partial_output
                    or arrival
                    or workstation
                    or browser_interactions
                    or browser_upload
                    or browser_collection
                ),
                "invalid_steps",
            )
            try:
                request["required_steps"] = ws.ordered_steps(
                    required_steps, browser, request.get("required_checks", [])
                )
            except ws.WorkspaceError as exc:
                raise StorageError(str(exc)) from None
            except ExecutionError:
                raise StorageError("invalid_arguments") from None
        branch = task is not None and task.branch_files is not None
        if branch:
            names = task.branch_files
            _require(bool(names) == workspace and len(set(names)) == len(names), "invalid_task")
        _require(isinstance(limits, Limits))
        if limits != DEFAULT_LIMITS:
            request["limits"] = limits.model_dump()
        transaction = (
            nullcontext(admission) if admission is not None else self._transaction("api", owner)
        )
        with self.admissions.observe(admission is not None) as replay, transaction as db:
            if partial_output:
                _require(authorization.current(db)[1], "policy_access")
            speech = channel and channel.get("speech")
            frame = channel and channel.get("frame")
            if frame:
                _, rules = authorization.current(db)
                member = rules and rules.subject(owner, recipient)
                _require(
                    member
                    and frame["kind"] in member.capture
                    and frame_data
                    and sha256(frame_data).hexdigest() == frame["sha256"],
                    "policy_access",
                )
            if arrival is not None:
                version, rules = authorization.current(db)
                target = arrival.get("target", {})
                _require(
                    target.get("policy") in _policy_digests(rules)
                    and target.get("version") == (version or None),
                    "policy_changed",
                )
                if rules:
                    inherited = set(arrival.get("handling", {}).get("labels", []))
                    _require(
                        inherited
                        and inherited <= rules.classes.keys()
                        and all("transfer" in rules.classes[label].delivery for label in inherited),
                        "policy_access",
                    )
            if task:
                _, rules = authorization.current(db)
                if rules:
                    sender = rules.subject(owner, recipient)
                    _require(sender and sender.approve, "policy_access")
                _lock_members(db, task.plan_id)
            if opening:
                lookup = (*owner, _digest([recipient, key]))
                created = db.execute(
                    """INSERT INTO sessions(tenant_id,user_id,opening)
                    VALUES (%s,%s,%s) ON CONFLICT (tenant_id,user_id,opening)
                    DO NOTHING RETURNING id""",
                    lookup,
                ).fetchone()
                opened = (
                    created
                    or db.execute(
                        """SELECT id FROM sessions
                     WHERE tenant_id=%s AND user_id=%s AND opening=%s""",
                        lookup,
                    ).fetchone()
                )
                _require(opened, "not_found")
                session_id = opened["id"]
                if created and initial_files is not None:
                    _publish(db, owner, session_id, initial_files, 0, git_source)
            session = db.execute(
                "SELECT id FROM sessions WHERE id=%s FOR UPDATE", (session_id,)
            ).fetchone()
            _require(session, "not_found")
            existing = db.execute(
                "SELECT id, session_id, request_digest FROM runs WHERE coalesce(parent_session,session_id)=%s AND request_key=%s",
                (session_id, key),
            ).fetchone()
            if existing:
                _require(access.permitted(db, sessions=[existing["session_id"]]), "policy_access")
                before = _event(db, existing, "run.queued")
                # A retry cannot assign an old run to a new recipient.
                if "recipient" not in before:
                    request.pop("recipient", None)
                for field in (
                    "prerequisites",
                    "branch_source",
                    "summaries",
                    "memory_index",
                    "workspace_guide",
                    "mcp_policy",
                    "patch_hook",
                    "repair_policy",
                    "continuity_version",
                    "context_plan",
                    "context_summary",
                ):
                    if field in before:
                        request[field] = before[field]
                # Replays use the original pin. Older uploads had no input pin.
                if workspace and "input_revision" in before:
                    request.update(
                        input_revision=before["input_revision"],
                        input_digest=before["input_digest"],
                    )
                _require(existing["request_digest"] == _digest(request), "conflict")
                replay()
                return existing["id"]
            _require(not opening or created, "conflict")
            if procedure is not None:
                _procedure_sources(
                    db, owner, procedure["outcomes"], request.get("required_reads", [])
                )
            if mcp:
                version, rules = authorization.current(db)
                _require(rules and mcp in rules.mcp and rules.mcp[mcp].entries, "policy_tool")
                if mcp_sampling:
                    server = rules.mcp[mcp]
                    _require(
                        any(row.tool == mcp_sampling for row in server.sampling)
                        and any(
                            e.kind == "tools" and e.name == mcp_sampling for e in server.entries
                        ),
                        "policy_tool",
                    )
                if mcp_roots:
                    server = rules.mcp[mcp]
                    _require(
                        mcp_roots.listed(server)
                        and any(
                            entry.kind == "tools" and entry.name == mcp_roots.tool
                            for entry in server.entries
                        ),
                        "policy_tool",
                    )
                request["mcp_policy"] = version
            if speech:
                revision, rules = authorization.current(db)
                member = rules and rules.subject(owner, recipient)
                _require(
                    member and "audio" in member.capture and revision == speech["policy"],
                    "policy_access",
                )
                db.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                    (_digest([*owner, recipient, "audio", speech["stream"]]),),
                )
                previous = db.execute(
                    """SELECT position,observed FROM speech_turns WHERE actor=%s AND stream=%s ORDER BY position DESC LIMIT 1""",
                    (recipient, speech["stream"]),
                ).fetchone()
                _require(
                    speech["sequence"] == (previous["position"] + 1 if previous else 1)
                    and (not previous or previous["observed"] <= speech["timestamp_ms"]),
                    "conflict",
                )
                now = db.execute(
                    "SELECT extract(epoch FROM clock_timestamp())*1000 AS ms"
                ).fetchone()["ms"]
                _require(speech["timestamp_ms"] <= now < speech["expires_ms"], "expired")
            if frame:
                db.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                    (_digest([*owner, recipient, frame["stream"]]),),
                )
                previous = db.execute(
                    """SELECT position,observed FROM visual_inputs WHERE actor=%s AND stream=%s ORDER BY position DESC LIMIT 1""",
                    (recipient, frame["stream"]),
                ).fetchone()
                _require(
                    frame["sequence"] == (previous["position"] + 1 if previous else 1)
                    and (not previous or previous["observed"] <= frame["timestamp_ms"]),
                    "conflict",
                )
                now = db.execute(
                    "SELECT extract(epoch FROM clock_timestamp())*1000 AS ms"
                ).fetchone()["ms"]
                _require(frame["timestamp_ms"] <= now < frame["expires_ms"], "expired")
            if channel and "event" in channel:
                event = channel["event"]
                now = db.execute("SELECT extract(epoch FROM clock_timestamp()) AS now").fetchone()[
                    "now"
                ]
                _require(event["issued"] <= now < event["expires"], "expired")
            if task:
                board = _tasks(db, session_id, task.plan_id)
                entry = board["tasks"].get(task.id)
                if task.retry_of:
                    # Keep the original plan label for dependencies. Each attempt
                    # gets a distinct assignment ID and an immutable child run.
                    items = board["tasks"].values()
                    _require(
                        branch
                        and not entry
                        and all(t.get("assignment_id") != task.id for t in items)
                        and all(
                            a["id"] != task.id for t in items for a in t.get("failed_attempts", ())
                        ),
                        "conflict",
                    )
                    entry = next((t for t in items if t.get("run_id") == task.retry_of), None)
                    _require(
                        entry
                        and entry["session_id"] != session_id
                        and entry["status"] == "failed"
                        and task.retry_of not in board["unreleased_guests"]
                        and not _outstanding(db, task.retry_of),
                        "conflict",
                    )
                _require(
                    not board["inactive"]
                    and board["digest"] == task.digest
                    and board["workspace_image"] == request.get("workspace_image")
                    and board["revision"]
                    and entry
                    and (task.retry_of or entry["status"] == "ready")
                    and entry["goal"] == prompt
                    and entry["success"] == task.criterion,
                    "conflict",
                )
                if duty := entry.get("delegation"):
                    required = {duty["assignee"], duty["reviewer"]}
                    required.update(board["tasks"][k]["review"]["by"] for k in duty["receive"])
                    _require(
                        duty["assignee"] == recipient and required <= eligible, "role_mismatch"
                    )
                    _require(branch, "invalid_task")
                    if duty["receive"]:
                        request["summaries"] = {
                            k: board["tasks"][k]["review"]["summary"] for k in duty["receive"]
                        }
                if entry["after"]:
                    request["prerequisites"] = {
                        i: {
                            "run_id": board["tasks"][i]["run_id"],
                            "digest": board["tasks"][i]["result_digest"],
                        }
                        for i in entry["after"]
                    }
            _check_session(db, session_id, task.plan_id if branch else None)
            parent = None
            if branch:
                parent = session_id
                session_id = db.execute(
                    "INSERT INTO sessions(tenant_id,user_id) VALUES (%s,%s) RETURNING id", owner
                ).fetchone()["id"]
                if workspace:
                    original = _snapshot(db, parent)
                    _require(set(names) <= original["files"].keys(), "invalid_task")
                    subset = {name: original["files"][name] for name in names}
                    _publish(db, owner, session_id, subset, 0)
                    request["branch_source"] = {
                        "session_id": parent,
                        "version": original["version"],
                        "digest": original["digest"],
                    }
            if workspace:
                initial = _snapshot(db, session_id, body=bool(mcp_roots or repair))
                if repair:
                    argv = required_checks[0].argv
                    _require(
                        len(argv) >= 2
                        and argv[0] == "python"
                        and not argv[1].startswith("-")
                        and argv[1].endswith(".py")
                        and argv[1] in initial["files"]
                        and repair.path in initial["files"]
                        and 0 < len(initial["files"][repair.path]) <= 2048
                        and repair.path not in argv
                        and not any(
                            part.lower() in ws.PROTECTED for part in repair.path.split("/")
                        ),
                        "invalid_check",
                    )
                if mcp_roots:
                    _require(mcp_roots.present(initial["files"]), "invalid_root")
                request.update(input_revision=initial["version"], input_digest=initial["digest"])
                revision, rules = authorization.current(db)
                if repair:
                    _require(rules, "policy_access")
                    request["repair_policy"] = revision
                subject = rules and rules.subject(owner, recipient)
                if rules and (hook := rules.patch_binding(subject, revision)):
                    request["patch_hook"] = hook
                if subject and subject.workspace_guide:
                    try:
                        request["workspace_guide"] = guidance.build(
                            subject.workspace_guide, revision, _snapshot(db, session_id)["files"]
                        )
                    except ValueError:
                        raise StorageError("context_changed") from None
            if memory is not None:
                version, rules = authorization.current(db)
                _memory_lock(db, owner)
                page, labels = _memory_page(db, rules, owner, recipient, memory)
                request["memory_index"] = {"policy": version, **page}
                authorization.remember(
                    db, session_id, labels, {item["path"] for item in page["items"]}
                )
            summary_plan = request.get("continuity")
            if (
                not opening
                and mode == "agent"
                and recipient
                and not (planning or task or desktop_name or channel or exact_result or repair)
            ):
                row = db.execute(
                    """SELECT q.data->'context_plan' AS plan FROM sessions s
                       JOIN events q ON s.id=q.session_id JOIN events a ON q.run_id=a.run_id
                      WHERE s.id=%s AND q.seq>s.history_after AND q.kind='run.queued'
                        AND q.data ? 'context_plan' AND q.data->>'recipient'=%s
                        AND q.data->>'workspace_image' IS NOT DISTINCT FROM %s
                        AND a.kind='run.succeeded' ORDER BY a.seq DESC LIMIT 1""",
                    (session_id, recipient, request.get("workspace_image")),
                ).fetchone()
                if summary_plan or row:
                    _memory_lock(db, owner)
                    if (
                        _stale_history(db, session_id)
                        or _stale_policy_history(db, session_id)
                        or _changed_guidance(db, session_id, request)
                    ):
                        _require(not summary_plan, "context_changed")
                    elif row:
                        if summary_plan:
                            # Preserve earlier pins on an extended checkpoint.
                            _require(
                                all(p in summary_plan["retain"] for p in row["plan"]["retain"]),
                                "context_changed",
                            )
                        else:
                            summary_plan = row["plan"]
            if summary_plan:
                request["context_plan"] = summary_plan
                request["continuity_version"] = authorization.current(db)[0]
                request["context_summary"] = _checkpoint_text(
                    db,
                    {
                        "session_id": session_id,
                        "user_id": owner[1],
                        "tenant_id": owner[0],
                        "workspace_image": request.get("workspace_image"),
                    },
                    request,
                    2**63 - 1,
                )
            if task and task.retry_of:
                prior = _event(db, {"id": task.retry_of}, "run.queued")
                # Only the attempt identity and per-run allowance can change.
                prior["task"] = {**prior["task"], "id": task.id, "retry_of": task.retry_of}
                prior.pop("limits", None)
                _require(prior == {k: v for k, v in request.items() if k != "limits"}, "conflict")
            digest = _digest(request)
            if workspace:
                previous = db.execute(
                    "SELECT 1 FROM guests WHERE session_id=%s AND released_at IS NULL",
                    (session_id,),
                ).fetchone()
                _require(not previous, "guest_cleanup_pending")
            try:
                run = db.execute(
                    """INSERT INTO runs(session_id,tenant_id,user_id,request_key,request_digest,mode,
                       workspace_image,plan_id,deadline,parent_session,browser,desktop_binding,repair)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
                    (
                        session_id,
                        *owner,
                        key,
                        digest,
                        mode,
                        request.get("workspace_image"),
                        task.plan_id if task else None,
                        board["budget"]["deadline"] if task else None,
                        parent,
                        browser,
                        request.get("desktop", {}).get("binding"),
                        repair is not None,
                    ),
                ).fetchone()
            except psycopg.Error as exc:
                if exc.sqlstate == "PA001":
                    raise StorageError("queue_full") from None
                raise
            _, rules = authorization.current(db)
            _require(not exact_result or rules, "policy_access")
            if rules:
                if frame:
                    authorization.remember(
                        db, session_id, {rules.frames[frame["kind"]]}, {"@" + frame["kind"]}
                    )
                if speech:
                    authorization.remember(
                        db,
                        session_id,
                        {rules.frames["audio"], rules.frames["caption"]},
                        {"@audio", "@caption"},
                    )
                if procedure:
                    authorization.remember(
                        db, session_id, set(procedure["handling"]), set(procedure["origins"])
                    )
                if scheduled_labels:
                    authorization.remember(db, session_id, set(scheduled_labels))
                if arrival is not None:
                    authorization.remember(db, session_id, inherited, arrival_sources or set())
                if parent:
                    authorization.inherit(db, parent, session_id)
                for prior in request.get("prerequisites", {}).values():
                    source = db.execute(
                        "SELECT session_id FROM runs WHERE id=%s", (prior["run_id"],)
                    ).fetchone()
                    authorization.inherit(db, source["session_id"], session_id)
                revision = _snapshot(db, session_id) if workspace else {}
                subject, labels, origins, permissions = authorization.context(
                    db, rules, run, recipient, [request, revision]
                )
                _require(permissions and authorization.matches(subject, request), "policy_access")
                if mcp:
                    _require(
                        mcp_calls.NAME in permissions[1]
                        and rules.permits_mcp(subject, labels, mcp),
                        "policy_tool",
                    )
                if required_steps:
                    _require(
                        all(step.tool in permissions[1] for step in required_steps), "policy_tool"
                    )
                if exact_result:
                    _require(exact_result.tool in permissions[1], "policy_tool")
                    _require(
                        all("exact" in rules.classes[c].delivery for c in labels), "policy_access"
                    )
                if partial_output:
                    _require(_can_stream(rules, subject, labels), "policy_access")
                if speech:
                    _require(
                        all(
                            {"listen", "caption_store"} <= set(rules.classes[c].delivery)
                            for c in labels
                        ),
                        "policy_access",
                    )
                    db.execute(
                        """INSERT INTO speech_turns(run_id,session_id,tenant_id,user_id,actor,stream,position,observed)
                      VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (
                            run["id"],
                            session_id,
                            *owner,
                            recipient,
                            speech["stream"],
                            speech["sequence"],
                            speech["timestamp_ms"],
                        ),
                    )
                if frame:
                    _require(
                        all("frame_store" in rules.classes[c].delivery for c in labels),
                        "policy_access",
                    )
                    db.execute(
                        """INSERT INTO visual_inputs(run_id,session_id,tenant_id,user_id,actor,stream,position,observed,pixels)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (
                            run["id"],
                            session_id,
                            *owner,
                            recipient,
                            frame["stream"],
                            frame["sequence"],
                            frame["timestamp_ms"],
                            frame_data,
                        ),
                    )
                authorization.remember(db, session_id, labels, origins)
            if request.get("summaries"):
                _memory_lock(db, owner)
                _check_summaries(db, request)
            if not opening and (
                _stale_history(db, session_id)
                or _stale_policy_history(db, session_id)
                or _changed_guidance(db, session_id, request)
            ):
                # The session lock and single active run place this boundary
                # after all prior turns and before the newly queued one.
                db.execute("UPDATE sessions SET history_after=seq WHERE id=%s", (session_id,))
            self._append(db, run, "run.queued", request)
            return run["id"]

    @contextmanager
    def _observe_run(self, owner, run_id):
        # A row lock here would hide a queued run from SKIP LOCKED workers.
        # Read status, events and receipts from one owner-scoped snapshot.
        with self._transaction("api", owner, snapshot=True) as db:
            run = db.execute("SELECT * FROM runs WHERE id=%s", (run_id,)).fetchone()
            _require(run, "not_found")
            # A run can be looked up after admission without its ID in the route.
            _require(access.permitted(db, sessions=[run["session_id"]]), "policy_access")
            yield db, run

    def output_page(self, owner, run_id, page: ws.ReadOutput):
        with self._observe_run(owner, run_id) as (db, run):
            result = _output_page(db, run, page)
            _require(access.permitted(db, content=result, workspace=True), "policy_access")
            return result

    def run_workspace(self, owner: Owner, run_id: str, *, git=False) -> dict:
        """Export the revision produced by this run, even after a later upload."""
        _require(self.workspace_image, "workspace_disabled")
        with self._observe_run(owner, run_id) as (db, run):
            _require(run["status"] in ("succeeded", "failed", "cancelled"), "conflict")
            request = _event(db, run, "run.queued")
            _require(run["workspace_image"] and "input_revision" in request, "not_found")
            version, digest, _ = _workspace_chain(db, run, request, revisions=[] if git else None)
            snapshot = _snapshot(db, run["session_id"], version)
            _require(snapshot["digest"] == digest, "conflict")
            selection = {}
            if git:
                _require(
                    run["status"] == "succeeded"
                    and not _outstanding(db, run_id)
                    and run["request_digest"] == _digest(request),
                    "conflict",
                )
                current = _snapshot(db, run["session_id"], body=False)
                _require(
                    current["version"] == version and current["digest"] == digest,
                    "workspace_advanced",
                )
                initial = _snapshot(db, run["session_id"], request["input_revision"])
                _require(
                    "git_source" in initial and initial["digest"] == request["input_digest"],
                    "git_source_required",
                )
                selection = {
                    "initial": initial,
                    "edits": [
                        call.get("applied_changes", call["args"]["changes"])
                        for call, _, _ in _completed(db, run)
                        if call["name"] == "workspace_patch"
                    ],
                }
            result = {
                **selection,
                "run_id": run_id,
                "session_id": run["session_id"],
                "run_status": run["status"],
                "model_usage": _meter(db, run),
                "image": run["workspace_image"],
                "version": version,
                "digest": digest,
                "files": snapshot["files"],
            }
            _require(access.permitted(db, content=result, workspace=True), "policy_access")
            return result

    def transfer_status(self, owner, run_id):
        with self._observe_run(owner, run_id) as (db, run):
            row = db.execute(
                """SELECT s.seq,t.operation,t.cursor,t.receipt FROM sessions s
                LEFT JOIN station_transfers t ON t.session_id=s.id AND t.run_id=%s
                WHERE s.id=%s""",
                (run_id, run["session_id"]),
            ).fetchone()
            return {**row, "confirmed_through": row["cursor"] if row["receipt"] else None}

    def get_run(self, owner: Owner, run_id: str, *, observations=False) -> dict:
        with self._observe_run(owner, run_id) as (db, run):
            request = _event(db, run, "run.queued")
            recipient = request.get("recipient")
            receipt = db.execute(
                """SELECT event_id,received_at FROM delivery_receipts WHERE run_id=%s""",
                (run_id,),
            ).fetchone()
            success = _event(db, run, "run.succeeded")
            if success and "repair" in request:
                _repair_recipient(db, request)
            if success and "exact_result" in request:
                _require(success["result"] == _exact_value(db, run, request), "conflict")
            failure = _event(db, run, "run.failed")
            outstanding = _outstanding(db, run_id)
            pause = None
            status = run["status"]
            if status in ("queued", "running", "awaiting_approval") and (row := _pause(db, run)):
                status = "paused" if row["confirmed_at"] else "pausing"
                pause = {
                    "id": row["id"],
                    "requested_by": row["requested_by"],
                    "checkpoint": _checkpoint(db, run, row["id"]) if row["confirmed_at"] else None,
                }
            approval = _approval(db, run) if run["status"] == "awaiting_approval" else None
            question = None
            interaction = None
            if approval and run["mcp_poll_at"]:
                interaction = _interaction(db, run, outstanding)
                approval = None
                if status == "awaiting_approval":
                    status = (
                        "awaiting_mcp_release"
                        if "sample" in interaction
                        else "awaiting_mcp_review"
                        if "answer" in interaction
                        else "awaiting_mcp_input"
                    )
            if approval and approval["effect"] == "input":
                question, approval = approval, None
                if status == "awaiting_approval":
                    status = "awaiting_input"
            result = {
                "id": run_id,
                "session_id": run["session_id"],
                "status": status,
                "background_approval": run["background_approval"]
                if run["status"] in ("queued", "running")
                else None,
                "pause": pause,
                "delivery": {"recipient": recipient, "receipt": receipt} if recipient else None,
                "result": success and success["result"],
                **({"untrusted": True} if success and "exact_result" in request else {}),
                **({"draft": success["draft"]} if success and "draft" in success else {}),
                "error": failure and failure["error"],
                "reads": _read_evidence(db, run),
                "checks": _checks(db, run),
                "unconfirmed_command": outstanding,
                **({"mcp_input": interaction} if interaction else {}),
                **(
                    {
                        "mcp_task": {
                            **task,
                            "poll_at": run["mcp_poll_at"],
                            "cancellation": run["mcp_cancel"],
                        }
                    }
                    if outstanding and (task := _remote_task(db, run, outstanding))
                    else {}
                ),
                "guest_allocated": bool(
                    db.execute(
                        "SELECT 1 FROM guests WHERE run_id=%s AND released_at IS NULL", (run_id,)
                    ).fetchone()
                ),
                "limits": _limits(db, run).model_dump(),
                "deadline": run["deadline"] and run["deadline"].isoformat(),
                "model_usage": _meter(db, run),
                "model_attempts": _attempts(db, run_id),
                **({"plan_budget": _budget(db, run["plan_id"])} if run["plan_id"] else {}),
                "approval": approval,
                "question": question,
            }
            if success:
                result["result_origin"] = _result_origin(request)
            if observations and request.get("browser"):
                result["browser_observations"] = _browser_observations(db, run)
            if request.get("partial_output") and status == "running":
                attempt = db.execute(
                    """SELECT ordinal AS attempt,
                    greatest(0,floor(extract(epoch FROM (clock_timestamp()-dispatch_at))*1000))::bigint AS elapsed_ms,
                    EXISTS(SELECT FROM events e WHERE e.run_id=m.run_id AND e.kind='model.partial'
                        AND (e.data->>'attempt')::int=m.ordinal) AS has_prefix
                    FROM model_attempts m WHERE run_id=%s AND generation=%s
                    AND dispatch_at IS NOT NULL AND finished_at IS NULL ORDER BY ordinal DESC LIMIT 1""",
                    (run_id, run["generation"]),
                ).fetchone()
                if attempt:
                    result["active_model"] = attempt
            _require(access.permitted(db, content=result), "policy_access")
            return result

    def pending_delivery(self, owner, recipient, after=None, limit=50):
        """One page of terminal runs with no receipt from their destination."""
        _require(type(limit) is int and 1 <= limit <= 100)
        with self._transaction("api", owner) as db:
            rows = db.execute(
                """SELECT r.id,r.session_id,r.status FROM runs r
                   JOIN events q ON q.run_id=r.id AND q.kind='run.queued'
                   WHERE r.status IN ('succeeded','cancelled','failed')
                     AND q.data->>'recipient'=%s AND NOT q.data ? 'channel' AND r.id>%s
                     AND NOT EXISTS (SELECT FROM delivery_receipts d WHERE d.run_id=r.id)
                   ORDER BY r.id LIMIT %s""",
                (recipient, after or "", limit + 1),
            ).fetchall()
            _require(
                access.permitted(db, sessions={r["session_id"] for r in rows[:limit]}),
                "policy_access",
            )
            return {
                "items": rows[:limit],
                "next": rows[limit - 1]["id"] if len(rows) > limit else None,
            }

    def delivery_alerts(self, owner, actor, seconds, after=None, limit=50):
        """Report stale outcomes to an authorized reviewer of this owner, without payloads."""
        _require(0 <= seconds < 2**31 and 1 <= limit <= 100)
        with self._transaction("api", owner, snapshot=True) as db:
            _, rules = authorization.current(db)
            subject = rules.subject(owner, actor) if rules else None
            _require(subject and subject.approve, "policy_access")
            rows = db.execute(
                """SELECT r.id,r.session_id,q.data->>'recipient' AS recipient,r.status,
                            last.id AS event_id,last.created_at AS ended_at
                      FROM runs r JOIN events q ON q.run_id=r.id AND q.kind='run.queued'
                      JOIN LATERAL (SELECT id,created_at FROM events
                        WHERE run_id=r.id AND kind IN ('run.succeeded','run.failed','run.cancelled','approval.expired','approval.rejected')
                        ORDER BY seq DESC LIMIT 1) last ON true
                      WHERE r.status IN ('succeeded','cancelled','failed') AND q.data ? 'recipient' AND r.id>%s
                        AND last.created_at <= statement_timestamp() - %s * interval '1 second'
                        AND NOT EXISTS (SELECT FROM delivery_receipts d WHERE d.run_id=r.id)
                      ORDER BY r.id LIMIT %s""",
                (after or "", seconds, limit + 1),
            ).fetchall()
            page = rows[:limit]
            _require(
                access.permitted(db, sessions={r["session_id"] for r in rows}, content=rows),
                "policy_access",
            )
            return {"items": page, "next": page[-1]["id"] if len(rows) > limit else None}

    def acknowledge(self, owner, run_id, recipient, event_id):
        """Acknowledge an exact terminal event without advancing the event cursor."""
        _require(_text(event_id) and _text(recipient))
        with self._transaction("api", owner) as db:
            # The target event and its queued recipient are immutable. A unique
            # receipt serializes retries, including a retry after a lost response.
            row = db.execute(
                """SELECT r.*, q.data->>'recipient' AS recipient FROM runs r
                   JOIN events q ON q.run_id=r.id AND q.kind='run.queued'
                   WHERE r.id=%s AND NOT q.data ? 'channel'""",
                (run_id,),
            ).fetchone()
            _require(row, "not_found")
            _require(row["recipient"] == recipient, "recipient_mismatch")
            request = _event(db, row, "run.queued")
            if "repair" in request and row["status"] == "succeeded":
                _repair_recipient(db, request)
            self._receipt_for(db, owner, row, recipient, event_id)

    def channel_delivery(self, owner, recipient, key, reply, event_id, *, playback=None):
        """Look up a channel message without exposing any other session or event."""
        with self._transaction("api", owner) as db:
            row = db.execute(
                """SELECT r.*, q.data FROM runs r
                   JOIN events q ON q.run_id=r.id AND q.kind='run.queued'
                   JOIN sessions s ON s.id=r.session_id
                   WHERE s.opening=%s AND r.request_key=%s FOR SHARE OF s""",
                (_digest([recipient, key]), key),
            ).fetchone()
            _require(row and row["data"].get("recipient") == recipient, "not_found")
            origin = row["data"].get("channel", {})
            _require(all(origin.get(k) == v for k, v in reply.items()), "not_found")
            _require(access.permitted(db, sessions=[row["session_id"]]), "policy_access")
            _, rules = authorization.current(db)
            _require(rules, "policy_access")
            subject, labels, _, permissions = authorization.context(
                db, rules, row, recipient, row["data"]
            )
            _require(
                authorization.matches(subject, row["data"])
                and permissions
                and all("channel" in rules.classes[c].delivery for c in labels),
                "policy_access",
            )
            if event_id:
                self._receipt_for(db, owner, row, recipient, event_id)
            delivered = db.execute(
                "SELECT 1 FROM delivery_receipts WHERE run_id=%s", (row["id"],)
            ).fetchone()
            result = {
                "id": row["id"],
                "message": reply["message"],
                "status": row["status"],
                "acknowledged": bool(delivered),
            }
            if playback:
                _require("speech" in origin and row["status"] == "succeeded", "conflict")
            if (not delivered or playback) and row["status"] in (
                "succeeded",
                "cancelled",
                "failed",
            ):
                terminal = db.execute(
                    """SELECT id, data FROM events WHERE run_id=%s
                    AND kind IN ('run.succeeded','run.failed','run.cancelled','approval.expired','approval.rejected')
                    ORDER BY seq DESC LIMIT 1""",
                    (row["id"],),
                ).fetchone()
                _require(terminal, "conflict")
                answer = terminal["data"].get("result")
                labels.update(rules.classify(answer))
                _require(
                    rules.eligible(subject, labels)
                    and all("channel" in rules.classes[c].delivery for c in labels),
                    "policy_access",
                )
                if playback:
                    _require(
                        playback.event_id == terminal["id"] and isinstance(answer, str), "conflict"
                    )
                    _require(
                        all("speaker" in rules.classes[c].delivery for c in labels), "policy_access"
                    )
                    return _playback(db, row["id"], playback, answer, bool(delivered))
                result.update(event_id=terminal["id"], result=answer)
                if answer is not None:
                    result["result_origin"] = _result_origin(row["data"])
            return result

    def _receipt_for(self, db, owner, row, recipient, event_id):
        run_id = row["id"]
        event = db.execute(
            "SELECT kind FROM events WHERE id=%s AND run_id=%s", (event_id, run_id)
        ).fetchone()
        outcomes = {
            "succeeded": ("run.succeeded",),
            "failed": ("run.failed",),
            "cancelled": ("run.cancelled", "approval.expired", "approval.rejected"),
        }
        _require(event and event["kind"] in outcomes.get(row["status"], ()), "conflict")
        db.execute(
            """INSERT INTO delivery_receipts
                (run_id,session_id,tenant_id,user_id,recipient,event_id)
               VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT (run_id) DO NOTHING""",
            (run_id, row["session_id"], *owner, recipient, event_id),
        )
        saved = db.execute(
            "SELECT recipient,event_id FROM delivery_receipts WHERE run_id=%s", (run_id,)
        ).fetchone()
        _require(saved == {"recipient": recipient, "event_id": event_id}, "conflict")

    def events(self, owner: Owner, run_id: str, after: int = 0) -> list[dict]:
        _require(type(after) is int and 0 <= after < 2**63)
        with self._observe_run(owner, run_id) as (db, run):
            rows = db.execute(
                """SELECT id, session_id, run_id, seq, kind, data, actor, generation,
                          policy_version, schema_version, created_at::text AS created_at
                   FROM events WHERE run_id=%s AND seq>%s ORDER BY seq""",
                (run_id, after),
            ).fetchall()
            request = _event(db, run, "run.queued")
            if "repair" in request and any(
                r["kind"] in ("answer.deferred", "run.succeeded") for r in rows
            ):
                _repair_recipient(db, request)
            if "exact_result" in request:
                _exact_events(db, run, request, rows)
            if any(r["kind"] == "model.partial" for r in rows):
                actor = access.active.get()
                current, rules = authorization.current(db)
                recipient = request["recipient"]
                subject, labels, _, _ = authorization.context(db, rules, run, recipient, request)
                allowed = (not actor or actor.actor == recipient) and _can_stream(
                    rules, subject, labels
                )
                for row in rows:
                    if row["kind"] == "model.partial" and (
                        not allowed or row["data"]["version"] != current
                    ):
                        row.update(kind="model.withheld", data={})
            _require(access.permitted(db, content=rows), "policy_access")
            return rows

    def history(self, owner: Owner, session_id: str, mode: str, workspace_image=None) -> list[dict]:
        _require(mode in MODES)
        with self._transaction("worker", owner) as db:
            session = db.execute(
                "SELECT history_after FROM sessions WHERE id=%s", (session_id,)
            ).fetchone()
            _require(session, "not_found")
            if _stale_history(db, session_id) or _stale_policy_history(db, session_id):
                return []
            pairs = _history_pairs(db, session_id, mode, workspace_image, session["history_after"])
            messages = []
            for pair in reversed(pairs):
                messages.append({"role": "user", "content": pair["prompt"]})
                messages.append({"role": "assistant", "content": pair["result"]})
            return messages

    def jobs(self, owner, *, run_id=None, after=None, limit=50):
        """Discover allocated guests or inspect all command dispositions for a run."""
        _require(type(limit) is int and 1 <= limit <= 100)
        with self._transaction("api", owner) as db:
            if run_id is not None:
                _require(
                    db.execute("SELECT 1 FROM runs WHERE id=%s", (run_id,)).fetchone(), "not_found"
                )
            # A patch may launch two guests in sequence. Never expose the
            # host container or daemon identifiers.
            where = (
                "g.released_at IS NULL AND g.session_id>%s ORDER BY g.session_id LIMIT %s"
                if run_id is None
                else "g.run_id=%s ORDER BY s.seq"
            )
            rows = db.execute(
                sql.SQL("""SELECT g.run_id,g.session_id,g.call_id,s.generation,
                          r.status AS run_status,s.created_at AS dispatched_at,g.released_at,
                          s.seq AS start_seq,CASE WHEN s.kind='hook.started' THEN 'patch_hook.'||(s.data->>'phase')||coalesce('.'||(s.data->>'check'),'')
                            ELSE q.data->'call'->>'name' END AS tool,
                          (q.data->'call'->>'version')::bigint AS revision,
                          t.data AS terminal,
                          CASE WHEN c.kind='hook.checked' THEN CASE WHEN c.data->'accepted'='true'::jsonb
                                THEN 'passed' ELSE 'rejected' END
                              ELSE c.data->'result'->'command'->>'status' END AS outcome,
                          CASE WHEN g.released_at IS NOT NULL THEN 'released'
                               WHEN r.status<>'running' OR s.generation<>r.generation
                                   OR r.lease_until<=statement_timestamp()
                                   OR r.deadline<=statement_timestamp() THEN 'stopping'
                               WHEN t.id IS NOT NULL AND g.terminal_until>statement_timestamp()
                                   THEN 'terminal_ready'
                               WHEN t.id IS NOT NULL THEN 'terminal_unresponsive'
                               ELSE 'dispatched'
                          END AS state
                   FROM guests g JOIN runs r ON r.id=g.run_id
                   JOIN events s ON s.run_id=g.run_id AND s.kind IN ('tool.started','hook.started')
                       AND s.data->>'call_id'=g.call_id
                   JOIN events q ON q.run_id=g.run_id AND q.kind IN ('approval.requested','approval.revised')
                       AND q.data->>'id'=s.data->>'approval_id'
                   LEFT JOIN events t ON t.run_id=g.run_id AND t.kind='terminal.ready'
                       AND t.data->>'call_id'=g.call_id AND t.generation=s.generation
                   LEFT JOIN events c ON c.run_id=g.run_id AND c.kind=CASE WHEN s.kind='hook.started'
                           THEN 'hook.checked' ELSE 'tool.completed' END
                       AND c.data->>'call_id'=g.call_id
                   WHERE """)
                + sql.SQL(where),
                (after or "", limit + 1) if run_id is None else (run_id,),
            ).fetchall()
            _require(
                access.permitted(db, sessions={r["session_id"] for r in rows[:limit]}),
                "policy_access",
            )
            if run_id is not None:
                return {"items": rows}
            return {
                "items": rows[:limit],
                "next": rows[limit - 1]["session_id"] if len(rows) > limit else None,
            }

    def _confirm_pause(self, db, run, pause):
        # The worker can finish an in-flight operation, but cannot manufacture
        # an observation if it died between dispatch and receipt.
        op = _outstanding(db, run["id"])
        if op and not _remote_task(db, run, op):
            _require(run["status"] == "running", "conflict")
            self._stop(db, run, "command_unresolved", {"usage": None})
            return
        updated = db.execute(
            """UPDATE pauses SET confirmed_at=clock_timestamp() WHERE run_id=%s AND id=%s
               AND confirmed_at IS NULL AND resumed_at IS NULL""",
            (run["id"], pause["id"]),
        )
        _require(updated.rowcount == 1, "conflict")
        waiting = run["status"] == "awaiting_approval"
        if run["status"] == "running":
            _release(db, run, "queued")
        approval = _approval(db, run)
        limits = _limits(db, run)
        usage = _meter(db, run)
        calls = _event(db, run, "run.queued").get("max_tool_calls", 1)
        checkpoint = {
            "id": pause["id"],
            "return_to": "awaiting_approval" if waiting else "queued",
            "approval_id": approval and approval["id"],
            "generation": run["generation"],
            "image": run["workspace_image"],
            "revision": _snapshot(db, run["session_id"], body=False)
            if run["workspace_image"]
            else None,
            "limits": limits.model_dump(),
            "model_usage": usage,
            "remaining": {
                "requests": max(0, limits.requests - usage["requests"]),
                "tokens": max(
                    0, limits.tokens - (usage["reported_tokens"] or 0) - usage["reserved_tokens"]
                ),
                "tool_calls": calls - len(_completed(db, run)),
            },
            "deadline": run["deadline"] and run["deadline"].isoformat(),
            "deferred": _event(db, run, "answer.deferred") is not None,
            **({"plan_budget": _budget(db, run["plan_id"])} if run["plan_id"] else {}),
        }
        self._append(db, run, "run.paused", checkpoint)

    def pause(self, owner, run_id, tag, by):
        with self._transaction("api", owner) as db:
            run = _run(db, run_id)
            return self._pause_run(db, run, tag, by)

    def _pause_run(self, db, run, tag, by):
        run_id = run["id"]
        _require(run["status"] in ("queued", "running", "awaiting_approval"), "conflict")
        previous = _pause(db, run)
        if previous:
            _require(previous["id"] == tag, "conflict")
            return "paused" if previous["confirmed_at"] else "pausing"
        row = db.execute(
            """INSERT INTO pauses(run_id,session_id,tenant_id,user_id,id,requested_by)
               VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id""",
            (run_id, run["session_id"], run["tenant_id"], run["user_id"], tag, by),
        ).fetchone()
        _require(row, "conflict")
        actor = {**run, "worker": by}
        self._append(db, actor, "pause.requested", {"id": tag})
        if run["status"] == "running":
            return "pausing"
        self._confirm_pause(db, actor, row)
        return "paused"

    def resume(self, owner, run_id, tag, by):
        with self._transaction("api", owner) as db:
            run = _run(db, run_id)
            if run["plan_id"]:
                control = _plan_control(db, run["plan_id"])
                _require(not control or control["action"] == "resume", "conflict")
            self._resume_run(db, run, tag, by)

    def _resume_run(self, db, run, tag, by):
        run_id = run["id"]
        pause = db.execute(
            "SELECT * FROM pauses WHERE run_id=%s AND id=%s", (run_id, tag)
        ).fetchone()
        _require(pause and pause["confirmed_at"], "conflict")
        if pause["resumed_at"]:
            return
        checkpoint = _checkpoint(db, run, tag)
        _require(
            run["status"] == checkpoint["return_to"]
            and run["generation"] == checkpoint["generation"]
            and run["workspace_image"] == checkpoint["image"]
            and (
                not run["workspace_image"]
                or (
                    self.workspace_image == run["workspace_image"]
                    and _snapshot(db, run["session_id"], body=False) == checkpoint["revision"]
                )
            ),
            "conflict",
        )
        _require(_time_remaining(db, run), "time_limit")
        if run["status"] == "awaiting_approval":
            approval = _approval(db, run)
            _require(approval["id"] == checkpoint["approval_id"], "conflict")
            _require(not _expired(db, approval), "expired")
        self._append(
            db,
            {**run, "worker": by},
            "run.resumed",
            {"id": tag, "cursor": checkpoint["cursor"]},
        )
        db.execute(
            "UPDATE pauses SET resumed_at=clock_timestamp() WHERE run_id=%s AND id=%s",
            (run_id, tag),
        )

    def emergency_stop(self, owner, session_id, incident, executor=None):
        """Fence first. An unavailable executor cannot roll the stop back."""
        _require(isinstance(incident, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", incident))
        with _ledger(self.dsn) as db:
            db.execute("SET LOCAL search_path TO pg_catalog, polyagent, pg_temp")
            _require(
                db.execute("""SELECT 1 FROM pg_class WHERE oid='emergency_stops'::regclass
                    AND pg_get_userbyid(relowner)=current_user""").fetchone(),
                "policy_access",
            )
            # Serialize with opening-key retries, branches and owner reads. A
            # worker instead holds the affected run lock when it admits an effect.
            db.execute(
                "SELECT pg_advisory_xact_lock(hashtext('polyagent.owner'),hashtext(%s))",
                (_digest(owner),),
            )
            _scope(db, owner)
            # The table owner might inherit the API's restrictive policy.
            db.execute("SET LOCAL ROLE polyagent_worker")
            _require(
                db.execute(
                    "SELECT 1 FROM sessions WHERE id=%s AND tenant_id=%s AND user_id=%s",
                    (session_id, *owner),
                ).fetchone(),
                "not_found",
            )
            previous = db.execute(
                "SELECT * FROM emergency_stops WHERE stop_id=%s", (session_id,)
            ).fetchone()
            if not previous:
                db.execute("SET LOCAL ROLE polyagent_api")
                active = db.execute(
                    """SELECT * FROM runs WHERE session_id=%s AND
                      status IN ('queued','running','awaiting_approval') FOR UPDATE""",
                    (session_id,),
                ).fetchone()
                if active:
                    _release(db, active, "cancelled")
                    self._append(
                        db, {**active, "worker": None}, "run.cancelled", {"emergency": True}
                    )
                db.execute("RESET ROLE")
                db.execute(
                    """INSERT INTO emergency_stops(stop_id,tenant_id,user_id,incident,active_run,prior_lease)
                             VALUES (%s,%s,%s,%s,%s,%s)""",
                    (
                        session_id,
                        *owner,
                        incident,
                        active and active["id"],
                        active and active["lease_until"],
                    ),
                )

        # Never take a container ID from the operator. A racing worker can
        # report an independently completed release before this lock is acquired.
        with self._transaction("worker", owner) as db:
            stop = db.execute(
                """SELECT *,prior_lease > clock_timestamp() AS unexpired
                               FROM emergency_stops WHERE stop_id=%s""",
                (session_id,),
            ).fetchone()
            _require(stop, "conflict")
            result = {
                "session_id": session_id,
                "fenced": True,
                "incident": stop["incident"],
                "stopped_at": stop["stopped_at"].isoformat(),
                "operator": stop["operator_name"],
                "cancelled": stop["active_run"],
                "worker": "unconfirmed"
                if stop["unexpired"]
                else "lease_elapsed"
                if stop["prior_lease"]
                else "no_lease",
                "guest": "none_pending",
                "mcp_tasks_to_check": db.execute(
                    """SELECT count(*) AS pending FROM runs
                    WHERE session_id=%s AND status='cancelled' AND mcp_poll_at IS NOT NULL""",
                    (session_id,),
                ).fetchone()["pending"],
            }
            guest = db.execute(
                """SELECT g.*,r.workspace_image FROM guests g JOIN runs r ON r.id=g.run_id
                WHERE g.session_id=%s AND g.released_at IS NULL FOR UPDATE OF g""",
                (session_id,),
            ).fetchone()
            if guest:
                result.update(guest="unconfirmed", guest_run=guest["run_id"])
                if not executor or executor.image != guest["workspace_image"]:
                    result["error"] = "executor_required"
                    return result
                try:
                    self._reclaim(db, executor, guest)
                except StorageError as exc:
                    if str(exc) == "conflict":
                        raise
                    result["error"] = str(exc)
                    return result
                result["guest"] = "reclaimed"
            return result

    def cancel(self, owner: Owner, run_id: str) -> bool:
        """Fence further work and return whether guest cleanup remains unconfirmed."""
        with self._transaction("api", owner) as db:
            run = _run(db, run_id)
            if run["status"] == "cancelled":
                _require(_event(db, run, "run.cancelled") is not None, "conflict")
            else:
                _require(run["status"] in ("queued", "running", "awaiting_approval"), "conflict")
                _release(db, run, "cancelled")
                self._append(db, {**run, "worker": None}, "run.cancelled", {})
            return bool(
                db.execute(
                    "SELECT 1 FROM guests WHERE run_id=%s AND released_at IS NULL", (run_id,)
                ).fetchone()
            )

    def expire_one(self, worker: str, mode: str) -> bool:
        """Sweep one expired review, paused run, queued background command or export."""
        _require(_text(worker) and mode in MODES)
        with self._transaction("worker") as db:
            run = db.execute(
                """SELECT * FROM runs WHERE mode=%s AND (
                   (status='awaiting_approval' AND (approval_until <= statement_timestamp()
                      OR deadline <= statement_timestamp()))
                   OR (status='queued' AND deadline <= statement_timestamp()
                       AND (background_approval IS NOT NULL OR plan_id IS NOT NULL OR EXISTS (
                           SELECT FROM pauses p WHERE p.run_id=runs.id AND
                           p.confirmed_at IS NOT NULL AND p.resumed_at IS NULL))))
                   ORDER BY least(approval_until, deadline) FOR UPDATE SKIP LOCKED LIMIT 1""",
                (mode,),
            ).fetchone()
            if not run:
                due = db.execute("""SELECT id,tenant_id,user_id FROM artifacts
                    WHERE retired_at IS NULL AND expires_at<=statement_timestamp()
                    ORDER BY expires_at LIMIT 1""").fetchone()
                if not due:
                    return False
                _scope(db, (due["tenant_id"], due["user_id"]))
                # Queue visibility is read-only. Take the write lock after scoping the owner.
                retired = db.execute(
                    """UPDATE artifacts SET body=NULL,retired_at=clock_timestamp()
                    WHERE id=%s AND retired_at IS NULL AND expires_at<=clock_timestamp()""",
                    (due["id"],),
                )
                return retired.rowcount == 1
            _scope(db, (run["tenant_id"], run["user_id"]))
            if run["status"] == "awaiting_approval" and run["mcp_poll_at"]:
                error = (
                    "time_limit"
                    if not _time_remaining(db, run)
                    else "expired"
                    if _expired(db, _approval(db, run))
                    else "mcp_task_expired"
                )
                self._stop(db, {**run, "worker": worker}, error, {"usage": None})
                return True
            if not _time_remaining(db, run) and (
                run["status"] == "queued" or run["deadline"] <= run["approval_until"]
            ):
                self._stop(db, {**run, "worker": worker}, "time_limit", {"usage": None})
                return True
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

    def claim(
        self, worker: str, lease_seconds: int, mode: str, *, background: bool = False
    ) -> dict | None:
        """Separate model work from the approved command queue, even after lease loss."""
        _require(
            type(background) is bool
            and (not background or (mode == "agent" and self.workspace_image))
        )
        _duration(lease_seconds)
        _require(_text(worker) and mode in MODES)
        with self._transaction("worker") as db:
            picked = db.execute(
                """SELECT id FROM runs WHERE mode=%s AND (background_approval IS NOT NULL)=%s
                           AND (workspace_image IS NULL OR workspace_image=%s)
                           AND (%s OR NOT browser)
                           AND (desktop_binding IS NULL OR desktop_binding=ANY(%s))
                           AND (mcp_poll_at IS NULL OR mcp_poll_at<=statement_timestamp())
                           AND NOT EXISTS (SELECT FROM guests g WHERE g.run_id=runs.id AND g.released_at IS NULL)
                           AND NOT EXISTS (SELECT FROM pauses p WHERE p.run_id=runs.id
                             AND p.confirmed_at IS NOT NULL AND p.resumed_at IS NULL)
                           AND (status='queued'
                           OR (status='running' AND lease_until <= clock_timestamp()))
                        ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1""",
                (
                    mode,
                    background,
                    self.workspace_image,
                    self.browser,
                    [device.binding for device in self.devices.values()],
                ),
            ).fetchone()
            if not picked:
                return None
            # READ COMMITTED gives this statement a new snapshot after the run
            # lock. The candidate scan may predate a just-committed dispatch.
            run = db.execute(
                """UPDATE runs SET status='running', worker=%s, generation=generation+1,
                       lease_until=clock_timestamp()+%s * interval '1 second'
                   WHERE id=%s AND (background_approval IS NOT NULL)=%s
                   AND (mcp_poll_at IS NULL OR mcp_poll_at<=clock_timestamp())
                   AND NOT EXISTS (SELECT FROM pauses p WHERE p.run_id=runs.id
                        AND p.confirmed_at IS NOT NULL AND p.resumed_at IS NULL)
                   AND NOT EXISTS (SELECT FROM guests g
                       WHERE g.run_id=runs.id AND g.released_at IS NULL) RETURNING runs.*""",
                (worker, lease_seconds, picked["id"], background),
            ).fetchone()
            if not run:
                return None
            owner = (run["tenant_id"], run["user_id"])
            _scope(db, owner)
            request = _event(db, run, "run.queued")
            _require(request and _digest(request) == run["request_digest"], "conflict")
            _require(request["mode"] == run["mode"], "conflict")
            _require(request.get("workspace_image") == run["workspace_image"], "conflict")
            _require(request.get("browser", False) == run["browser"], "conflict")
            _require(
                request.get("desktop", {}).get("binding") == run["desktop_binding"], "conflict"
            )
            if "desktop" in request:
                self._device(run, request)
            _require(request.get("task", {}).get("plan_id") == run["plan_id"], "conflict")
            if run["deadline"] is None or run["generation"] == 1:
                db.execute(
                    """UPDATE runs SET deadline=least(deadline,clock_timestamp()+%s * interval '1 second')
                       WHERE id=%s""",
                    (_limits(db, run).seconds, run["id"]),
                )
            approved = _approved(db, run)
            claim = {
                "id": run["id"],
                "policy_version": db.execute(
                    "SELECT coalesce(max(version),0) AS version FROM model_policies"
                ).fetchone()["version"],
                "session_id": run["session_id"],
                "generation": run["generation"],
                "mode": request["mode"],
                "approved": approved and approved["call"],
            }
            if background:
                _require(
                    approved
                    and approved["id"] == run["background_approval"]
                    and approved["call"]["name"] in ("run_command", "open_terminal"),
                    "conflict",
                )
                _require(
                    db.execute(
                        """SELECT 1 FROM events WHERE run_id=%s AND kind='approval.granted'
                    AND data->>'id'=%s AND data->'background'='true'::jsonb""",
                        (run["id"], approved["id"]),
                    ).fetchone(),
                    "conflict",
                )
            claim["plan_id"] = run["plan_id"]
            claim["claim_seq"] = self._append(
                db, run, "run.claimed", {"background": True} if background else {}
            )
            if background:
                return claim
            policy_tools = []
            channel = request.get("channel", {})
            plain_service = (
                channel.get("source", {}).get("service")
                and ("event" in channel or "schedule" in channel)
                and not channel["attachments"]
                and not run["workspace_image"]
            )
            service_text = False
            if "workspace_guide" in request or plain_service:
                _, current = authorization.current(db)
                if current:
                    member, labels, _, grants = authorization.context(
                        db, current, run, request.get("recipient"), request
                    )
                    if grants and plain_service:
                        service_text = not grants[1]
                    elif grants:
                        if not current.allows_patch(member, labels):
                            grants[1].discard("workspace_patch")
                        policy_tools = sorted(grants[1])
            return {
                **claim,
                "owner": owner,
                "prompt": request["prompt"],
                "frame": bool(channel.get("frame")),
                "speech": bool(channel.get("speech")),
                "service_text": service_text,
                "partial_output": request.get("partial_output", False),
                "mcp": request.get("mcp"),
                "memory_index": request.get("memory_index"),
                "workspace_guide": request.get("workspace_guide"),
                "policy_tools": policy_tools,
                "context_summary": request.get("context_summary"),
                "context_chars": request.get("context_plan", {}).get("max_chars"),
                "deferred": _event(db, run, "answer.deferred"),
                "destination": request.get("workstation", {}).get("destination")
                or request.get("arrival", {}).get("target", {}).get("destination"),
                "workspace_image": run["workspace_image"],
                "planning": request.get("planning", False),
                "task": request.get("task"),
                "procedure": request.get("procedure"),
                "required_steps": request.get("required_steps"),
                "summaries": request.get("summaries"),
                "allow_questions": request.get("allow_questions", False),
                "max_tool_calls": request.get("max_tool_calls", 1),
                "exact_result": request.get("exact_result"),
                "required_reads": request.get("required_reads", []),
                "browser": request.get("browser", False) and self.browser,
                "desktop": request.get("desktop"),
                "browser_interactions": request.get("browser_interactions", False),
                "browser_upload": request.get("browser_upload", False) and self.browser,
                "browser_collection": request.get("browser_collection", False) and self.browser,
                "repair": request.get("repair"),
                "check_commands": [
                    c["argv"] for c, _ in _check_slots(request.get("required_checks", []))
                ],
                "step": approved["step"] if approved else 0,
                "previous": _previous(db, run, approved),
            }

    @contextmanager
    def _leased(self, run_id, generation, *, enforce_time=True, boundary=False, settle=False):
        limit = None
        paused = False
        with self._transaction("worker") as db:
            run = _run(db, run_id)
            _scope(db, (run["tenant_id"], run["user_id"]))
            _owns_lease(db, run, generation)
            try:
                # Roll back a write that crosses the deadline before recording
                # the terminal transition under the same run lock.
                with db.transaction():
                    if enforce_time:
                        _require(_time_remaining(db, run), "time_limit")
                    if boundary and (request := _pause(db, run)):
                        self._confirm_pause(db, run, request)
                        paused = True
                    else:
                        yield db, run
                        if settle and (request := _pause(db, run)):
                            self._confirm_pause(db, run, request)
                            paused = True
                    if enforce_time:
                        _require(_time_remaining(db, run), "time_limit")
            except StorageError as exc:
                if str(exc) not in LIMIT_ERRORS:
                    raise
                limit = str(exc)
                totals = db.execute(
                    """SELECT sum(tokens) AS reported, bool_or(tokens IS NULL) AS partial
                       FROM model_attempts WHERE run_id=%s AND generation=%s""",
                    (run_id, generation),
                ).fetchone()
                total = totals["reported"]
                usage = _usage(
                    int(total) if total is not None else None,
                    total is not None and totals["partial"],
                )
                self._stop(db, run, limit, usage)
            _owns_lease(db, run, generation)
        if limit:
            raise LimitExceeded(limit)
        if paused:
            raise RunPaused("paused")

    def renew(self, run_id: str, generation: int, lease_seconds: int) -> None:
        _duration(lease_seconds)
        with self._leased(run_id, generation, boundary=True) as (db, _):
            db.execute(
                "UPDATE runs SET lease_until=clock_timestamp()+%s * interval '1 second' WHERE id=%s",
                (lease_seconds, run_id),
            )

    def reserve(self, run_id: str, generation: int) -> int:
        with self._leased(run_id, generation, boundary=True) as (db, run):
            return self._reserve(db, run)

    def _reserve(self, db, run, history_ids=None, policy_seq=None):
        run_id, generation = run["id"], run["generation"]
        ordinal = _capacity(db, run)
        if run["followup"]:
            db.execute("UPDATE runs SET followup=false WHERE id=%s", (run_id,))
        db.execute(
            """INSERT INTO model_attempts
               (run_id, session_id, tenant_id, user_id, generation, ordinal, reserved,history_ids,policy_seq)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                run_id,
                run["session_id"],
                run["tenant_id"],
                run["user_id"],
                generation,
                ordinal,
                REQUEST_TOKENS,
                history_ids,
                policy_seq,
            ),
        )
        return ordinal

    def dispatch(self, run_id: str, generation: int, ordinal: int) -> None:
        with self._leased(run_id, generation, boundary=True) as (db, run):
            _require(not authorization.current(db)[1], "policy_required")
            self._dispatch(db, run, ordinal)

    def _dispatch(self, db, run, ordinal):
        run_id, generation = run["id"], run["generation"]
        _capacity(db, run, additional=0)
        changed = db.execute(
            """UPDATE model_attempts SET dispatch_at=clock_timestamp()
               WHERE run_id=%s AND generation=%s AND ordinal=%s AND dispatch_at IS NULL""",
            (run_id, generation, ordinal),
        )
        _require(changed.rowcount == 1, "conflict")

    @contextmanager
    def model_probe(
        self, destination, *, role="worker", version=None, run_id=None, deployment=None
    ):
        """Keep policy replacement behind this bounded metadata exchange."""
        with self._transaction(role) as db:
            if run_id is not None:
                _require(_unfenced(db, run_id), "conflict")
            current, rules = authorization.current(db)
            if run_id is not None:
                request = _event(db, {"id": run_id}, "run.queued")
                if request and "repair" in request:
                    _check_context_version(request, current)
                    _require(
                        rules
                        and any(
                            t.proxy() == destination
                            and not t.wire
                            and not t.external
                            and _internal(_endpoint(t.url).host)
                            for t in rules.targets.values()
                        ),
                        "policy_destination",
                    )
            if version is not None and current != version:
                raise GatewayError("policy_changed")
            if deployment is not None:
                if not rules or not any(
                    t.proxy() == destination and not t.wire and t.deployment == deployment
                    for t in rules.targets.values()
                ):
                    raise GatewayError("policy_destination")
            elif rules and not any(t.proxy() == destination for t in rules.targets.values()):
                raise GatewayError("policy_destination")
            yield bool(rules)

    def check_gateway(self, gateway, *, role="worker") -> None:
        """Check gateway readiness and, when pinned for cache partitioning, exact policy binding."""
        pinned = getattr(gateway, "cache_partition_deployment", None)
        deployed = gateway.check(
            guard=lambda: self.model_probe(gateway.destination, role=role, deployment=pinned)
        )
        if pinned is not None and deployed is not None:
            with self._transaction(role) as db:
                _, rules = authorization.current(db)
                if not rules or not rules.resolve(deployed):
                    raise GatewayError("policy_destination")

    @contextmanager
    def _mcp_connection(self, server, version, run_id=None):
        # An external HTTP client must close before an offline policy can commit.
        # The run and its lease have already been checked outside this lock.
        if not server.external and run_id is None:
            yield
            return
        with self._transaction("worker") as db:
            if run_id is not None and not _unfenced(db, run_id):
                raise mcp_client.Unavailable("mcp_policy_changed")
            if not server.external:
                yield
                return
            current, rules = authorization.current(db)
            if not rules or current != version or rules.network != "hybrid":
                raise mcp_client.Unavailable("mcp_policy_changed")
            yield

    def alternate(
        self,
        run_id,
        generation,
        ordinal,
        version,
        error,
        destination,
        messages,
        tools,
        choice,
        limit,
    ):
        """Authorize even the alternate probe before it can receive a credential."""
        with self._leased(run_id, generation, boundary=True) as (db, run):
            current, rules = authorization.current(db)
            _require(current == version and rules, "policy_changed")
            previous = db.execute(
                """SELECT e.data FROM model_attempts m JOIN events e
                       ON e.run_id=m.run_id AND e.seq=m.policy_seq
                       WHERE m.run_id=%s AND m.generation=%s AND m.ordinal=%s
                       AND m.finished_at IS NOT NULL AND m.tokens IS NULL AND e.kind='policy.model'""",
                (run_id, generation, ordinal),
            ).fetchone()
            _require(previous and error in ("http_429", "http_503"), "conflict")
            first = previous["data"]
            source = first["target"]
            queued = _event(db, run, "run.queued")
            route = rules.alternates.get(source)
            info = {"attempt": ordinal, "error": error, "version": current, "source": source}
            if (
                not route
                or first.get("cache_partition")
                or any(
                    key in queued
                    for key in ("workstation", "arrival", "procedure", "mcp_sampling", "repair")
                )
            ):
                self._append(db, run, "model.overload", {**info, "decision": "no_alternate"})
                return None
            target = rules.targets[route.target]
            subject = rules.subject((run["tenant_id"], run["user_id"]), first["subject"])
            allowed = rules.eligible(subject, set(first["labels"]))
            contract = authorization.qualification(
                rules.targets[source],
                target,
                tools,
                choice,
                limit,
                evidence=route.evidence,
                max_input_bytes=route.max_input_bytes,
            )
            size = len(
                json.dumps([messages, tools], ensure_ascii=False, separators=(",", ":")).encode()
            )
            bound = target.proxy()
            if not allowed or route.target not in allowed[0] or destination != bound:
                decision = "policy_destination"
            elif size > route.max_input_bytes:
                decision = "context_limit"
            elif contract not in route.contracts:
                decision = "unqualified"
            else:
                decision = "allowed"
            self._append(
                db,
                run,
                "model.overload",
                {
                    **info,
                    "target": route.target,
                    "contract": contract,
                    "evidence": route.evidence,
                    "input_bytes": size,
                    "region": target.region,
                    "decision": decision,
                },
            )
            if decision != "allowed":
                return None
            return {
                "attempt": ordinal,
                "version": version,
                "target": route.target,
                "tools": first["tools"],
                "labels": first["labels"],
            }

    def _cache_partition(
        self,
        db,
        run,
        request,
        *,
        version,
        rules,
        actor,
        subject,
        labels,
        permissions,
        target,
        unavailable,
        guide,
        summary,
        sampling,
        mcp_binding,
    ) -> str:
        """Derive a server-private opaque 64-hex cache partition for one authorized boundary.

        Uses only server-trusted policy, owner, actor, session, deployment and history cut state.
        No client input enters the derivation and neither the key nor the derived value is logged.
        """
        after = db.execute(
            "SELECT history_after FROM sessions WHERE id=%s", (run["session_id"],)
        ).fetchone()["history_after"]
        auth_tools = set(permissions[1]) if permissions else set()
        if rules and subject:
            if not rules.allows_patch(subject, labels):
                auth_tools.discard("workspace_patch")
            alias = request.get("mcp")
            if mcp_calls.NAME in auth_tools and (
                not alias or not rules.permits_mcp(subject, labels, alias)
            ):
                auth_tools.discard(mcp_calls.NAME)
        subject_unavailable = (
            sorted(
                p
                for p in unavailable
                if rules.eligible(subject, {subject.initial} | rules.document_labels(p))
            )
            if (rules and subject and unavailable)
            else []
        )
        isolated = bool(
            sampling
            or any(k in request for k in ("planning", "task", "desktop", "repair"))
            or request.get("channel", {}).get("frame")
            or request.get("channel", {}).get("speech")
        )
        boundary = {
            "v": 1,
            "tenant_id": run["tenant_id"],
            "user_id": run["user_id"],
            "subject": actor,
            "purpose": subject.purpose if subject else None,
            "channel": subject.channel.model_dump() if (subject and subject.channel) else None,
            "session_id": run["session_id"],
            "history_after": after,
            "isolated_run_id": run["id"] if isolated else None,
            "mode": run["mode"],
            "workspace_image": run["workspace_image"],
            "target": target,
            "deployment": rules.targets[target].deployment if target else None,
            "policy_version": version,
            "policy_digest": _policy_digests(rules)[0] if rules else None,
            "labels": sorted(labels),
            "authorized_tools": sorted(auth_tools),
            "subject_unavailable": subject_unavailable,
            "workspace_guide_digest": _digest(guide) if guide else None,
            "patch_hook_digest": _digest(request["patch_hook"])
            if request.get("patch_hook")
            else None,
            "continuity_digest": _digest([request["context_plan"], summary["text"]])
            if summary
            else None,
            "mcp_binding": mcp_binding,
        }
        payload = json.dumps(
            [_CACHE_PARTITION_DOMAIN, boundary],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return hmac.digest(self._cache_partition_key, payload, "sha256").hex()

    def begin_model(
        self,
        run_id,
        generation,
        destination,
        messages,
        names,
        *,
        menu=None,
        sampling=None,
        replacement=None,
        temperature=None,
        cache_partition: bool = False,
    ):
        """Take a single policy snapshot for admission, audit and cost reservation."""
        with self._leased(run_id, generation, boundary=True) as (db, run):
            version, rules = authorization.current(db)
            if replacement:
                _require(version == replacement["version"] and rules, "policy_changed")
            _require(
                not (cache_partition and (replacement or not rules)),
                "cache_partition_unsupported",
            )
            _memory_lock(db, (run["tenant_id"], run["user_id"]))
            _require(not _stale_policy_history(db, run["session_id"]), "policy_changed")
            _require(not _stale_history(db, run["session_id"]), "memory_changed")
            # A replacement preserves an active run's original receipt. An
            # explicit retirement or withdrawal fences even a replay.
            unavailable = authorization.unavailable(db, rules)
            for call, _, _ in _completed(db, run):
                if call["name"] == "read_document":
                    _require(call["path"] not in unavailable, "memory_changed")
                    _require(
                        not db.execute(
                            """SELECT 1 FROM memories m WHERE m.path=%s AND
                             ((m.version>%s AND m.retired) OR
                              (m.version=%s AND EXISTS(SELECT FROM memory_decisions d
                                                       WHERE d.withdrawn=ANY(m.sources))))""",
                            (call["path"], call["version"], call["version"]),
                        ).fetchone(),
                        "memory_changed",
                    )
            if run["plan_id"]:
                _check_summaries(db, _event(db, run, "run.queued"))
            reason = None
            summary = None
            policy_seq = None
            visual = None
            derived_partition = None
            request = _event(db, run, "run.queued")
            if "repair" in request:
                _check_context_version(request, version)
                _require(not replacement and names == {"workspace_patch"}, "policy_tool")
                target = rules and rules.resolve(destination)
                _require(
                    target
                    and not rules.targets[target].external
                    and not rules.targets[target].wire
                    and _internal(_endpoint(rules.targets[target].url).host),
                    "policy_destination",
                )
            if rules:
                if request.get("mcp") or request.get("patch_hook"):
                    _check_context_version(request, version)
                _procedure_scope(db, run, request)
                if request.get("context_plan"):
                    boundary = db.execute(
                        "SELECT seq FROM events WHERE run_id=%s AND kind='run.queued'", (run_id,)
                    ).fetchone()["seq"]
                    summary = _checkpoint_text(db, run, request, boundary)
                    _require(summary == request.get("context_summary"), "context_changed")
                    offset = 1
                    if bundle := request.get("workspace_guide"):
                        offset += bool(bundle["references"]) + bool(bundle["skills"])
                    offset += bool(request.get("memory_index"))
                    expected = [
                        {"role": "user", "content": summary["text"]},
                        *summary["recent"],
                        {"role": "user", "content": request["prompt"]},
                    ]
                    _require(
                        len(messages) >= offset + len(expected)
                        and messages[offset : offset + len(expected) - 1] == expected[:-1]
                        and messages[offset + len(expected) - 1]["role"] == "user"
                        and messages[offset + len(expected) - 1]["content"].startswith(
                            request["prompt"]
                        ),
                        "context_changed",
                    )
                frame = request.get("channel", {}).get("frame")
                speech = request.get("channel", {}).get("speech")
                actor = request.get("recipient")
                if "memory_index" in request:
                    stored = request["memory_index"]
                    _require(stored["policy"] == version, "policy_changed")
                    current, current_labels = _memory_page(
                        db,
                        rules,
                        (run["tenant_id"], run["user_id"]),
                        actor,
                        MemoryPage.model_validate(request["memory"]),
                    )
                    _require(stored == {"policy": version, **current}, "memory_changed")
                    # A new classification can affect the ranking corpus
                    # without changing the top hits themselves.
                    authorization.remember(db, run["session_id"], current_labels)
                subject, labels, origins, permissions = authorization.context(
                    db, rules, run, actor, [request, messages]
                )
                if mcp_calls.NAME in names:
                    alias = request.get("mcp")
                    _require(
                        menu
                        and permissions
                        and mcp_calls.NAME in permissions[1]
                        and rules.permits_mcp(subject, labels, alias),
                        "policy_tool",
                    )
                    labels.update(rules.classify(menu))
                    labels.add(rules.mcp[alias].result)
                    origins.add("@mcp/" + alias)
                    permissions = rules.eligible(subject, labels)
                authorization.remember(db, run["session_id"], labels, origins)
                target = rules.resolve(destination)
                permitted = names & permissions[1] if permissions else set()
                if pin := request.get("procedure"):
                    _require(target == pin["target"], "policy_destination")
                    permitted.intersection_update(s["tool"] for s in pin["steps"])
                if "workspace_patch" in permitted:
                    _require(
                        request.get("patch_hook") == rules.patch_binding(subject, version),
                        "policy_changed",
                    )
                    if not rules.allows_patch(subject, labels):
                        permitted.remove("workspace_patch")
                if mcp_calls.NAME in permitted and not rules.permits_mcp(subject, labels, alias):
                    permitted.remove(mcp_calls.NAME)
                guide = request.get("workspace_guide")
                profile = subject and subject.workspace_guide if run["workspace_image"] else None
                context = {}
                if guide or profile:
                    _require(guide and profile and guide["policy"] == version, "policy_changed")
                    try:
                        actual = guidance.build(
                            profile, version, _snapshot(db, run["session_id"])["files"]
                        )
                    except ValueError:
                        raise StorageError("context_changed") from None
                    _require(guide == actual, "context_changed")
                    prefix = guidance.prefix(guide, permitted)
                    _require(
                        messages
                        and messages[0]["role"] == "system"
                        and guide["organization"] + "\n" + guidance.BOUNDARY
                        in messages[0]["content"]
                        and messages[1 : 1 + len(prefix)] == prefix,
                        "context_changed",
                    )
                    context = {
                        "context": {
                            "version": version,
                            "guide": _digest(guide),
                            "messages": _digest(messages),
                            "precedence": "organization",
                            "directory": guide["directory"],
                            "references": [item["path"] for item in guide["references"]],
                            "skills": [
                                item["name"]
                                for item in guide["skills"]
                                if guidance.available(item, permitted)
                            ],
                        }
                    }
                if (
                    not permissions
                    or not authorization.matches(subject, request)
                    or request.get("partial_output")
                    and not _can_stream(rules, subject, labels)
                ):
                    reason = "policy_access"
                elif (
                    target not in permissions[0]
                    or (replacement and target != replacement["target"])
                    or (cache_partition and rules.targets[target].wire)
                ):
                    reason = "policy_destination"
                elif replacement and (
                    sorted(permitted) != replacement["tools"]
                    or sorted(labels) != replacement["labels"]
                ):
                    reason = "policy_changed"
                elif speech:
                    if (
                        names
                        or "audio" not in subject.capture
                        or speech["policy"] != version
                        or not all(
                            {"listen", "caption_store", "caption"} <= set(rules.classes[c].delivery)
                            for c in labels
                        )
                    ):
                        reason = "policy_capture"
                    elif (
                        db.execute(
                            "SELECT extract(epoch FROM clock_timestamp())*1000 AS now"
                        ).fetchone()["now"]
                        >= speech["expires_ms"]
                    ):
                        reason = "frame_expired"
                elif frame:
                    if (
                        names
                        or frame["kind"] not in subject.capture
                        or not rules.targets[target].vision
                        or not all(
                            {frame["kind"], "frame_store"} <= set(rules.classes[c].delivery)
                            for c in labels
                        )
                    ):
                        reason = "policy_capture"
                    else:
                        row = db.execute(
                            """SELECT pixels,extract(epoch FROM clock_timestamp())*1000 AS now FROM visual_inputs WHERE run_id=%s FOR UPDATE""",
                            (run_id,),
                        ).fetchone()
                        if (
                            not row
                            or row["pixels"] is None
                            or sha256(row["pixels"]).hexdigest() != frame["sha256"]
                        ):
                            reason = "frame_unavailable"
                        elif row["now"] >= frame["expires_ms"]:
                            reason = "frame_expired"
                        else:
                            visual = (frame, bytes(row["pixels"]))
                            db.execute(
                                "UPDATE visual_inputs SET pixels=NULL WHERE run_id=%s", (run_id,)
                            )
                elif names and not permitted:
                    reason = "policy_tools"
                mcp_binding = (
                    {
                        "alias": alias,
                        "identity": rules.mcp[alias].identity(alias),
                        "menu_sha256": _digest(menu),
                    }
                    if mcp_calls.NAME in permitted and not reason
                    else None
                )
                if cache_partition and not reason:
                    derived_partition = self._cache_partition(
                        db,
                        run,
                        request,
                        version=version,
                        rules=rules,
                        actor=actor,
                        subject=subject,
                        labels=labels,
                        permissions=permissions,
                        target=target,
                        unavailable=unavailable,
                        guide=guide,
                        summary=summary,
                        sampling=sampling,
                        mcp_binding=mcp_binding,
                    )
                policy_seq = self._append(
                    db,
                    run,
                    "policy.model",
                    {
                        "version": version,
                        "subject": actor,
                        "purpose": subject.purpose if subject else None,
                        "labels": sorted(labels),
                        "target": target,
                        "deployment": rules.targets[target].deployment if target else None,
                        **({"alternate_for": replacement["attempt"]} if replacement else {}),
                        **(
                            {"temperature": temperature}
                            if temperature is not None and not reason and not replacement
                            else {}
                        ),
                        **({"cache_partition": True} if derived_partition is not None else {}),
                        "tools": sorted(permitted) if not reason else [],
                        "decision": reason or "allowed",
                        **(
                            {
                                "mcp": {
                                    "alias": alias,
                                    "identity": rules.mcp[alias].identity(alias),
                                    "definitions": [
                                        e.model_dump() for e in rules.mcp[alias].entries
                                    ],
                                    "menu_sha256": _digest(menu),
                                }
                            }
                            if mcp_calls.NAME in permitted and not reason
                            else {}
                        ),
                        **context,
                    },
                )
                names = permitted
            if not reason:
                if sampling:
                    _require(
                        rules and version and not names and not menu and not visual and not summary,
                        "policy_tool",
                    )
                    _capacity(db, run, additional=1 if "exact_result" in request else 2)
                    sampling(db, run, messages, policy_seq)
                if summary:
                    # A failed turn can quote a document in a question or
                    # command. Follow those sources during memory review too.
                    history_ids = [item["outcome"] for item in summary["sources"]]
                    self._append(
                        db,
                        run,
                        "context.compacted",
                        {
                            key: value
                            for key, value in summary.items()
                            if key not in ("recent", "text")
                        }
                        | {"messages": _digest(messages), "summary": _digest(summary["text"])},
                    )
                else:
                    history_ids = _sent_history(db, run, messages)
                ordinal = self._reserve(db, run, history_ids, policy_seq)
                self._dispatch(db, run, ordinal)
                return ModelAdmission(
                    ordinal, version, names, visual, cache_partition=derived_partition
                )
        raise StorageError(reason)

    def partial_text(self, run_id, generation, ordinal, version, offset, text):
        """Persist an unconfirmed text prefix under the same attempt, policy and lease."""
        with self._leased(run_id, generation) as (db, run):
            current, rules = authorization.current(db)
            if current != version or not rules or _pause(db, run):
                return
            request = _event(db, run, "run.queued")
            _require(request.get("partial_output"), "policy_access")
            subject, labels, _, _ = authorization.context(
                db, rules, run, request["recipient"], request
            )
            _require(_can_stream(rules, subject, labels), "policy_access")
            if _read_evidence(db, run)["missing"] or any(
                c["status"] != "passed" for c in _checks(db, run)
            ):
                return
            row = db.execute(
                """SELECT greatest(0,floor(extract(epoch FROM (clock_timestamp()-dispatch_at))*1000))::bigint AS ms
                FROM model_attempts WHERE run_id=%s AND generation=%s AND ordinal=%s
                AND dispatch_at IS NOT NULL AND finished_at IS NULL""",
                (run_id, generation, ordinal),
            ).fetchone()
            _require(row and text and 0 <= offset < offset + len(text) <= 8192, "conflict")
            self._append(
                db,
                run,
                "model.partial",
                {
                    "version": version,
                    "attempt": ordinal,
                    "offset": offset,
                    "elapsed_ms": row["ms"],
                    "text": text,
                },
            )

    def settle(
        self,
        run_id: str,
        generation: int,
        ordinal: int,
        tokens: int | None,
        *,
        policy_version=None,
        detail: TokenDetail | None = None,
        response_id_sha256: str | None = None,
    ) -> None:
        """A delayed report may settle its own reservation, never advance the run."""
        _usage(tokens, False)
        detail = detail or TokenDetail()
        for count in (detail.prompt_tokens, detail.completion_tokens, detail.cached_tokens):
            _usage(count, False)
        _require(response_id_sha256 is None or _hex64(response_id_sha256))
        with self._transaction("worker") as db:
            affected = []
            if tokens is not None and tokens > REQUEST_TOKENS:
                # Freeze membership through the wait recheck. Lock every
                # active sibling in a stable order before locking the plan.
                source = db.execute(
                    "SELECT coalesce(plan_id,id) AS plan FROM runs WHERE id=%s", (run_id,)
                ).fetchone()
                _require(source, "not_found")
                _lock_members(db, source["plan"])
                affected = db.execute(
                    """SELECT * FROM runs WHERE plan_id=%s
                       AND status IN ('queued','running','awaiting_approval')
                       ORDER BY id FOR UPDATE""",
                    (source["plan"],),
                ).fetchall()
            run = _run(db, run_id)
            _scope(db, (run["tenant_id"], run["user_id"]))
            if run["plan_id"]:
                _run(db, run["plan_id"])
            changed = db.execute(
                """UPDATE model_attempts SET tokens=%s, finished_at=clock_timestamp(),
                      prompt_tokens=%s,completion_tokens=%s,cached_tokens=%s,invalid_detail=%s,
                      response_id_sha256=%s
                   WHERE run_id=%s AND generation=%s AND ordinal=%s AND dispatch_at IS NOT NULL AND finished_at IS NULL""",
                (tokens, *detail, response_id_sha256, run_id, generation, ordinal),
            )
            _require(changed.rowcount == 1, "conflict")
            # No new reservation can be made while awaiting approval. A late
            # report is the only change to the headroom checked at proposal.
            # Serialize it with the decision without giving approvers ledger access.
            for pending in [run] + [r for r in affected if r["id"] != run_id]:
                if (
                    not pending
                    or pending["status"] != "awaiting_approval"
                    or pending["mode"] != "agent"
                ):
                    continue
                self._recheck_wait(db, pending)
            stale = policy_version is not None and authorization.current(db)[0] != policy_version
        _require(not stale, "policy_changed")

    def _recheck_wait(self, db, pending):
        # An earlier approval expiry is handled by the ordinary expiry flow.
        if pending["approval_until"] < pending["deadline"] and _expired(db, _approval(db, pending)):
            return
        try:
            _require(_time_remaining(db, pending), "time_limit")
            request = _event(db, pending, "run.queued")
            _capacity(
                db, pending, additional=_followup_requests(request, _approval(db, pending)["call"])
            )
        except StorageError as exc:
            if str(exc) not in LIMIT_ERRORS:
                raise
            self._stop(db, {**pending, "worker": "model-accounting"}, str(exc), {"usage": None})

    def _workspace_target(self, db, run, call):
        _require(
            self.workspace_image
            and self.workspace_image == run["workspace_image"]
            and call["policy"] == ws.POLICY
            and run["mode"] == "agent",
            "conflict",
        )
        request = _event(db, run, "run.queued")
        if request.get("planning"):
            _require(call["name"] in OBSERVATIONS, "planning_only")
        tree = _snapshot(db, run["session_id"])
        args = call["args"]
        bound = {
            **call,
            "image": self.workspace_image,
            "version": tree["version"],
            "workspace_sha256": tree["digest"],
        }
        name = call["name"]
        updated = None
        try:
            ws.TOOLS[name].model_validate(args)
            encoded = json.dumps(args)
            _require(len(encoded) <= 4096 and r"\u0000" not in encoded, "invalid_arguments")
            _require(
                not ws.SECRET.search(json.dumps(args, ensure_ascii=False)), "sensitive_content"
            )
            ws.validate(tree["files"])
            if name == "read_output":
                bound["source"] = _requested_page(db, run, request, args)["source"]
                if "exact_result" in request:
                    bound.update(
                        exact_result=request["exact_result"], recipient=request["recipient"]
                    )
            elif name == "workspace_patch":
                updated, diff, applied = ws.prepare_patch(tree["files"], args["changes"])
                if applied != args["changes"]:
                    bound["applied_changes"] = applied
                bound.update(changes=diff, next_sha256=_digest(updated))
                if hook := _event(db, run, "run.queued").get("patch_hook"):
                    bound["hook"] = hook
            elif name in ("workspace_collect", "workspace_upload"):
                request = _event(db, run, "run.queued")
                _require(
                    self.browser
                    and request.get("browser")
                    and request.get(
                        "browser_upload" if name == "workspace_upload" else "browser_collection"
                    ),
                    "browser_disabled",
                )
                action = uploads if name == "workspace_upload" else collection
                files = action.select(tree["files"], args)
                bound["browser"] = action.navigation(files, args)
                bound["input_sha256"] = sha256(
                    payload(files, None, browser=bound["browser"])
                ).hexdigest()
            elif name in ("workspace_browser", "workspace_interact"):
                request = _event(db, run, "run.queued")
                _require(self.browser and request.get("browser"), "browser_disabled")
                navigation = args
                if name == "workspace_interact":
                    _require(request.get("browser_interactions"), "browser_disabled")
                    completed = _completed(db, run)
                    _require(completed, "stale_observation")
                    previous, receipt, _ = completed[-1]
                    _require(
                        previous["name"] == "workspace_browser"
                        and all(
                            previous[k] == bound[k]
                            for k in ("version", "workspace_sha256", "image", "policy")
                        ),
                        "stale_observation",
                    )
                    command = receipt["result"]["command"]
                    _require(
                        command["input_sha256"] == previous["input_sha256"]
                        and command["image"] == previous["image"],
                        "conflict",
                    )
                    navigation = ws.interaction(previous, command, args)
                    bound["browser"] = navigation
                files = ws.browser_files(tree["files"], navigation)
                bound["input_sha256"] = sha256(payload(files, None, browser=navigation)).hexdigest()
            elif name in ("run_command", "open_terminal"):
                if args["argv"][0] == "python-export":
                    _require(
                        name == "run_command"
                        and len(args["argv"]) >= 3
                        and artifacts.NAME.fullmatch(args["argv"][1])
                        and args["argv"][1] not in tree["files"],
                        "invalid_arguments",
                    )
                screen = (args["rows"], args["columns"]) if name == "open_terminal" else None
                bound["input_sha256"] = sha256(
                    payload(tree["files"], args["argv"], screen=screen)
                ).hexdigest()
            else:
                ws.observe(tree["files"], name, args)
        except (KeyError, ValidationError, ExecutionError):
            raise StorageError("invalid_arguments") from None
        except ws.WorkspaceError as exc:
            raise StorageError(str(exc)) from None
        return bound, tree["files"], updated

    def ordered_calls(self, run_id, generation):
        """Determine the next approved operation's position after a page or restart."""
        with self._leased(run_id, generation) as (db, run):
            request = _event(db, run, "run.queued")
            calls = _expand_pages(request["required_steps"], _completed(db, run))
            _require(len(calls) <= request.get("max_tool_calls", 1), "required_step_limit")
            return calls

    def pending_check(self, run_id: str, generation: int) -> dict | None:
        """Only propose untested commands. A failed observation still needs a repair."""
        with self._leased(run_id, generation) as (db, run):
            checks = _checks(db, run)
            pending = [c for c in checks if c["status"] != "passed"]
            if not pending or any(
                c["status"] not in ("missing", "stale_revision") for c in pending
            ):
                return None
            request = _event(db, run, "run.queued")
            if request.get("procedure") or _read_evidence(db, run)["missing"]:
                return None
            approval = _approved(db, run)
            if len(pending) + (approval["step"] if approval else 0) > request.get(
                "max_tool_calls", 1
            ):
                return None
            return {
                "id": str(uuid4()),
                "name": "run_command",
                "policy": ws.POLICY,
                "args": {"argv": pending[0]["argv"]},
            }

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
        required_check: bool = False,
    ) -> None:
        _duration(ttl_seconds)
        tokens = _usage(usage, usage_partial)
        _require(type(attempts) is int and 0 <= attempts <= 3)
        _require(isinstance(call, dict) and _text(call.get("id")))
        remote = call.get("name") == mcp_calls.NAME
        question = call.get("name") == "ask_user"
        document = call.get("name") == "read_document"
        if document:
            _require(set(call) == {"id", "name", "path", "version", "policy"})
            _require(type(call["version"]) is int and call["version"] > 0)
            _require(call["policy"] == self.policy, "conflict")
        elif remote:
            _require(
                set(call) == {"name", "id", "args", "policy"}
                and call["policy"] == mcp_calls.POLICY,
                "invalid_arguments",
            )
            args = mcp_calls.Request.model_validate(call["args"])
            parsed = args.arguments()
            client = self._mcp_client(run_id, generation, [call, parsed])
            entry = mcp_calls.select(client.review(), args)
        elif question:
            _require(
                set(call) == {"id", "name", "args", "policy"} and call["policy"] == QUESTION_POLICY
            )
            try:
                data = Question.model_validate(call["args"])
            except ValidationError:
                raise StorageError("invalid_arguments") from None
            _require(
                _text(data.question) and not ws.SECRET.search(data.question), "invalid_arguments"
            )
        else:
            _require(
                set(call) == {"id", "name", "args", "policy"}
                and call["name"] in (ws.TOOLS | desktop.TOOLS)
            )
        with self._leased(run_id, generation) as (db, run):
            request = _event(db, run, "run.queued")
            _require(request["mode"] in ("demo", "agent"), "conflict")
            if required_check:
                _require(
                    call["name"] == "run_command"
                    and any(
                        call["args"] == {"argv": c["argv"]}
                        for c in request.get("required_checks", [])
                    ),
                    "invalid_check",
                )
            _task_scope(db, run, request, call)
            if request["mode"] == "agent":
                _capacity(db, run, additional=_followup_requests(request, call))
            previous = _approved(db, run)
            step = previous["step"] + 1 if previous else 1
            _require(step <= request.get("max_tool_calls", 1), "conflict")
            if previous:
                _require(_receipt(db, run, previous), "conflict")
                replay = db.execute(
                    """SELECT 1 FROM events WHERE run_id=%s AND kind IN ('approval.requested','approval.revised','input.requested')
                       AND data->'call'->>'id'=%s""",
                    (run_id, call["id"]),
                ).fetchone()
                _require(not replay, "conflict")
            effect = "read"
            if question:
                _require(
                    request.get("allow_questions") and request.get("recipient"),
                    "questions_disabled",
                )
                call = {**call, "version": 1}
                effect = "input"
            elif remote:
                server = client.server
                alias = request["mcp"]
                call = {
                    **call,
                    "version": request["mcp_policy"],
                    "server": alias,
                    "identity": server.identity(alias),
                    "destination": server.url,
                    "issuer": server.issuer,
                    "external": server.external,
                    "server_version": server.version,
                    **({"tasks": True} if server.tasks and args.kind == "tools" else {}),
                    **(
                        {"elicitation": True}
                        if args.kind == "tools"
                        and request.get("allow_questions")
                        and any(p.tool == args.name for p in server.elicitation)
                        else {}
                    ),
                    "definition_sha256": entry["sha256"],
                    "arguments": parsed,
                }
                if args.kind == "tools" and request.get("mcp_roots", {}).get("tool") == args.name:
                    roots = mcp_client.Roots.model_validate(request["mcp_roots"])
                    call.update(
                        roots=roots.uris(),
                        workspace={
                            "version": request["input_revision"],
                            "digest": request["input_digest"],
                        },
                    )
                if args.kind == "tools" and request.get("mcp_sampling") == args.name:
                    call["sampling"] = next(
                        row.params() for row in server.sampling if row.tool == args.name
                    )
                    _clean_input(authorization.current(db)[1], call["sampling"])
                effect = "remote_call" if args.kind == "tools" else "remote_read"
            elif call["name"] in desktop.TOOLS:
                call = self._desktop_call(db, run, request, call)
                effect = "observe_screen" if call["name"] == "desktop_observe" else "control_screen"
            elif not document:
                call, _, _ = self._workspace_target(db, run, call)
                effect = {
                    "workspace_patch": "edit",
                    "run_command": "execute",
                    "open_terminal": "interactive",
                    "workspace_browser": "browse",
                    "workspace_collect": "collect",
                    "workspace_upload": "prepare_upload",
                    "workspace_interact": "interact",
                }.get(call["name"], "read")
            if exact := request.get("exact_result"):
                _match_exact(request, call)
                if remote:
                    mcp_calls.check_field(entry, exact["field"])
                call = {**call, "exact_result": exact, "recipient": request["recipient"]}
            authority = _tool_authority(db, run, call)
            if remote:
                authorization.remember(db, run["session_id"], set(authority["authority"]["labels"]))
            if document:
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
                **authority,
                "call": call,
                "step": step,
                "effect": effect,
                **tokens,
                "attempts": attempts,
                **({"origin": "required_check"} if required_check else {}),
            }
            if "required_steps" in request:
                data["origin"] = "required_step"
            if "repair" in request and not required_check:
                data["origin"] = "repair_read" if step == 2 else "required_proposal"
            self._append(db, run, "input.requested" if question else "approval.requested", data)
            db.execute(
                """UPDATE runs SET status='awaiting_approval', worker=NULL, lease_until=NULL,
                   approval_until=%s, followup=(parent_session IS NOT NULL) WHERE id=%s""",
                (row["expires_at"], run_id),
            )
            if request := _pause(db, run):
                self._confirm_pause(db, {**run, "status": "awaiting_approval"}, request)

    def answer(self, owner, question_id, digest, text, by):
        """The submitting credential can supply text without granting a tool."""
        _require(_text(text) and len(text) <= 2048 and not ws.SECRET.search(text))
        with self._transaction("api", owner) as db:
            row = db.execute(
                """SELECT run_id,digest FROM approvals WHERE id=%s""", (question_id,)
            ).fetchone()
            _require(row, "not_found")
            run = _run(db, row["run_id"])
            request = _event(db, run, "run.queued")
            _require(request.get("recipient") == by, "recipient_mismatch")
            _require(request.get("allow_questions") and row["digest"] == digest, "conflict")
            data = {"id": question_id, "digest": digest, "by": by, "text": text}
            saved = db.execute(
                """SELECT data FROM events WHERE run_id=%s AND kind='input.answered'
                       AND data->>'id'=%s""",
                (run["id"], question_id),
            ).fetchone()
            if saved:
                _require(saved["data"] == data, "conflict")
                return
            _require(run["status"] == "awaiting_approval" and not _pause(db, run), "conflict")
            current = _approval(db, run)
            _require(
                current and current["id"] == question_id and current["effect"] == "input",
                "conflict",
            )
            _capacity(db, run)
            _tool_authority(db, run, current["call"], prior=current)
            self._append(db, {**run, "worker": by}, "input.answered", data)
            db.execute("UPDATE runs SET status='queued' WHERE id=%s", (run["id"],))
            _require(_time_remaining(db, run), "time_limit")
            _require(not _expired(db, current), "expired")

    def consume_answer(self, run_id, generation, call):
        """Supply only the recorded reply to the specific question on replay."""
        with self._leased(run_id, generation, boundary=True) as (db, run):
            current = _approved(db, run)
            _require(
                current and current["call"] == call and current["effect"] == "input", "conflict"
            )
            request = _event(db, run, "run.queued")
            _require(
                request.get("allow_questions") and call["policy"] == QUESTION_POLICY, "conflict"
            )
            reply = db.execute(
                """SELECT data FROM events WHERE run_id=%s AND kind='input.answered'
                       AND data->>'id'=%s""",
                (run_id, current["id"]),
            ).fetchone()["data"]
            _require(reply["by"] == request["recipient"], "conflict")
            _tool_authority(db, run, call, prior=current)
            _capacity(db, run)
            receipt = _receipt(db, run, current)
            if receipt:
                return receipt["result"]
            with tool_span(current):
                result = {"version": call["version"], "content": reply["text"]}
                self._append(
                    db,
                    run,
                    "tool.completed",
                    {
                        "approval_id": current["id"],
                        "step": current["step"],
                        "digest": current["digest"],
                        "call_id": call["id"],
                        "result": result,
                    },
                )
                return result

    def revise(self, owner, approval_id, digest, args, by):
        """Supersede one pending proposal. Neither grant it nor renew its deadline."""
        _require(isinstance(args, dict) and _text(by))
        with self._transaction("api", owner) as db:
            row = db.execute(
                "SELECT run_id,digest FROM approvals WHERE id=%s", (approval_id,)
            ).fetchone()
            _require(row, "not_found")
            _require(row["digest"] == digest, "conflict")
            run = _run(db, row["run_id"])
            saved = db.execute(
                """SELECT data FROM events WHERE run_id=%s AND kind='approval.revised'
                AND data->>'replaces'=%s""",
                (run["id"], approval_id),
            ).fetchone()
            if saved:
                revision = saved["data"]
                _require(
                    revision["by"] == by and _digest(_arguments(revision["call"])) == _digest(args),
                    "conflict",
                )
                _require(access.permitted(db, content=revision), "policy_access")
                return revision

            _require(
                run["mode"] == "agent"
                and run["status"] == "awaiting_approval"
                and not run["mcp_poll_at"]
                and not _pause(db, run),
                "conflict",
            )
            current = _approval(db, run)
            _require(current and current["id"] == approval_id, "conflict")
            _require(_time_remaining(db, run), "time_limit")
            _require(not _expired(db, current), "expired")
            _require(current["effect"] != "input", "conflict")
            old = current["call"]
            _require("exact_result" not in old, "exact_mismatch")
            _capacity(db, run, additional=_followup_requests(_event(db, run, "run.queued"), old))
            _require(_arguments(old) != args, "unchanged")
            call = {"id": str(uuid4()), "name": old["name"], "policy": old["policy"]}
            if old["name"] == "read_document":
                _require(old["policy"] == self.policy, "conflict")
                _require(set(args) == {"path", "version"}, "invalid_arguments")
                _duration(args["version"])
                _require(_document(db, old["path"])["version"] == old["version"], "conflict")
                _path(args["path"])
                call.update(args)
            else:
                _require(
                    old["name"] in ws.TOOLS and old["image"] == self.workspace_image, "conflict"
                )
                call, _, _ = self._workspace_target(db, run, {**call, "args": args})
                _require(
                    call["workspace_sha256"] == old["workspace_sha256"]
                    and call["version"] == old["version"],
                    "conflict",
                )
            _task_scope(db, run, _event(db, run, "run.queued"), call)
            # An editor contributes content. Apply the editor's class before
            # checking the recipient, tool and reviewer in this same transaction.
            _, rules = authorization.current(db)
            if rules:
                editor = rules.subject(owner, by)
                _require(editor and editor.approve, "policy_reviewer")
                authorization.remember(db, run["session_id"], {editor.initial})
            authority = _tool_authority(db, run, call, prior=current, reviewer=by)
            if old["name"] == "read_document":
                _require(_document(db, args["path"])["version"] == args["version"], "conflict")
            if authority:
                authorization.remember(db, run["session_id"], set(authority["authority"]["labels"]))
            db.execute("SET LOCAL ROLE polyagent_approver")
            new = db.execute(
                """INSERT INTO approvals(run_id,session_id,tenant_id,user_id,digest,expires_at)
                   SELECT run_id,session_id,tenant_id,user_id,%s,expires_at FROM approvals
                   WHERE id=%s AND expires_at>clock_timestamp() RETURNING id,digest""",
                (_binding(run, call), approval_id),
            ).fetchone()
            _require(new, "expired")
            revision = {
                **new,
                **authority,
                "call": call,
                "effect": current["effect"],
                "step": current["step"],
                "expires_at": current["expires_at"],
                "replaces": approval_id,
                "by": by,
                "basis": "revise_flag",
                **({"origin": current["origin"]} if "origin" in current else {}),
            }
            self._append(db, {**run, "worker": by}, "approval.revised", revision)
            _require(_time_remaining(db, run), "time_limit")
            _require(not _expired(db, current), "expired")
            return revision

    def decide(
        self,
        owner: Owner,
        approval_id: str,
        digest: str,
        approve: bool,
        by: str,
        *,
        background: bool = False,
    ) -> None:
        """Record the decision, the deciding credential and the permission it relied on."""
        _require(type(approve) is bool and _text(by) and re.fullmatch(r"[\w.-]{1,64}", by))
        with self._transaction("approver", owner) as db:
            row = db.execute("SELECT run_id FROM approvals WHERE id=%s", (approval_id,)).fetchone()
            _require(row, "not_found")
            # A settlement that exhausted the allowance already terminated
            # the wait under this same lock. No grant may outlive that wait.
            run = _run(db, row["run_id"], missing="conflict")
            _require(run["status"] == "awaiting_approval" and not _pause(db, run), "conflict")
            approval = _approval(db, run)
            _require(
                not run["mcp_poll_at"]
                and approval_id == approval["id"]
                and digest == approval["digest"],
                "conflict",
            )
            _require(approval["effect"] != "input", "conflict")
            _require(
                type(background) is bool
                and (
                    not background
                    or (approve and approval["call"]["name"] in ("run_command", "open_terminal"))
                )
            )
            # Lock the session event cursor before checking deadlines so a wait
            # on sessions cannot commit a decision past expiry or time limit.
            _require(
                db.execute(
                    "SELECT id FROM sessions WHERE id=%s FOR NO KEY UPDATE",
                    (run["session_id"],),
                ).fetchone(),
                "conflict",
            )
            expired = _expired(db, approval)
            timed_out = not _time_remaining(db, run) and run["deadline"] <= run["approval_until"]
            if not timed_out and not expired and approve:
                call = approval["call"]
                _tool_authority(db, run, call, prior=approval, reviewer=by)
                if call["name"] == mcp_calls.NAME:
                    _require(
                        call["policy"] == mcp_calls.POLICY
                        and by != approval["authority"]["subject"],
                        "role_mismatch",
                    )
                elif call["name"] in desktop.TOOLS:
                    # The approver can read the bound proposal but not the run's prompt or tool results.
                    device = self._registered(run, call["display"])
                    _require(by == device.approver, "role_mismatch")
                elif call["name"] == "read_document":
                    _require(call["policy"] == self.policy, "conflict")
                    _require(_document(db, call["path"])["version"] == call["version"], "conflict")
                else:
                    snapshot = _snapshot(db, run["session_id"], body=False)
                    _require(
                        call["name"] in ws.TOOLS
                        and (
                            call["name"] != "workspace_collect"
                            or call["browser"]["limits"] == collection.limits()
                        )
                        and (
                            self.browser
                            or call["name"]
                            not in (
                                "workspace_browser",
                                "workspace_interact",
                                "workspace_collect",
                                "workspace_upload",
                            )
                        )
                        and call["policy"] == ws.POLICY
                        and self.workspace_image
                        and self.workspace_image == call["image"] == run["workspace_image"]
                        and snapshot["digest"] == call["workspace_sha256"]
                        and snapshot["version"] == call["version"],
                        "conflict",
                    )
                expired = _expired(db, approval)
                timed_out = (
                    not _time_remaining(db, run) and run["deadline"] <= run["approval_until"]
                )
            if timed_out:
                self._append(db, run, "limit.exceeded", {"error": "time_limit"})
                self._append(db, run, "run.failed", {"error": "time_limit", "usage": None})
                decision = None
            elif expired:
                decision = "approval.expired"
            elif approve:
                decision = "approval.granted"
            else:
                decision = "approval.rejected"
            data = {
                "id": approval_id,
                "digest": digest,
                "by": by,
                "basis": "deadline" if decision == "approval.expired" else "approve_flag",
            }
            route = None
            if decision == "approval.granted" and background:
                data["background"] = True
                route = approval_id
            status = "failed"
            if decision:
                self._append(db, {**run, "worker": by}, decision, data)
                status = "queued" if decision == "approval.granted" else "cancelled"
            db.execute(
                "UPDATE runs SET status=%s, background_approval=%s WHERE id=%s",
                (status, route, run["id"]),
            )
        _require(not timed_out, "time_limit")
        # Commit the terminal expiry event before reporting the stale decision.
        _require(not expired, "expired")

    def _device(self, run, request):
        device = self._registered(run, request.get("desktop", {}))
        _require(request["recipient"] == device.requester, "desktop_disabled")
        return device

    def _registered(self, run, scope):
        device = self.devices.get((run["tenant_id"], run["user_id"], scope.get("device")))
        _require(
            device and scope == device.scope() and device.binding == run["desktop_binding"],
            "desktop_disabled",
        )
        return device

    def _desktop_call(self, db, run, request, call):
        device = self._device(run, request)
        prior = _completed(db, run)
        try:
            bound = device.bind(
                {k: call[k] for k in ("name", "id", "policy", "args")},
                prior[-1][1]["result"] if prior else None,
            )
        except ValueError:
            raise StorageError("invalid_desktop_action") from None
        bound["history"] = [
            p["args"]["action"] for p, _, _ in prior if p["name"] == "desktop_input"
        ]
        return bound

    def _mcp_client(self, run_id, generation, data):
        def current(db, run):
            request = _event(db, run, "run.queued")
            version, rules = authorization.current(db)
            alias = request.get("mcp")
            _require(alias and rules, "policy_tool")
            _check_context_version(request, version)
            actor, labels, _, grants = authorization.context(
                db, rules, run, request["recipient"], data
            )
            _require(
                authorization.matches(actor, request)
                and grants
                and mcp_calls.NAME in grants[1]
                and rules.permits_mcp(actor, labels, alias),
                "policy_tool",
            )
            return alias, rules, version

        def authorize():
            with self._leased(run_id, generation, boundary=True) as (db, run):
                current(db, run)

        with self._leased(run_id, generation, boundary=True) as (db, run):
            alias, rules, version = current(db, run)
        return mcp_client.Discovery(
            alias,
            rules.mcp[alias],
            mcp_client.credential(alias),
            rules.network,
            authorize,
            connection=lambda: self._mcp_connection(rules.mcp[alias], version, run_id),
        )

    def mcp_input(self, owner, run_id, by, body):
        """Bind the requester's choice and a second credential's release to one prompt."""
        with self._transaction("api", owner) as db:
            run = _run(db, run_id)
            _require(
                run["status"] == "awaiting_approval" and run["mcp_poll_at"] and not _pause(db, run),
                "conflict",
            )
            op = _outstanding(db, run_id)
            approval = _approved(db, run)
            _require(
                op
                and approval
                and approval["id"] == op["approval_id"]
                and approval["digest"] == op["digest"],
                "conflict",
            )
            call = approval["call"]
            recipient = approval["authority"]["subject"]
            review = "approve" in body
            _require((by != recipient) if review else (by == recipient), "recipient_mismatch")
            _tool_authority(db, run, call, prior=approval, reviewer=by if review else None)
            _, rules = authorization.current(db)
            state = _remote_task(db, run, op)
            pending = _interaction(db, run, op)
            item = pending["prompt"]
            _require(
                state["taskId"] == item["taskId"] and state["status"] == "input_required",
                "conflict",
            )
            actor = {**run, "worker": by}
            _require(_time_remaining(db, run), "time_limit")
            _require(
                not _expired(db, approval) and _task_clock(db) < run["approval_until"], "expired"
            )
            if not review:
                _require(body["digest"] == item["prompt_digest"], "conflict")
                try:
                    answer = mcp_tasks.response(item, body["action"], body.get("content"))
                except mcp_client.Unavailable:
                    raise StorageError("invalid_answer") from None
                _clean_input(rules, answer)
                data = {
                    "call_id": call["id"],
                    "by": by,
                    "response": answer,
                    "answer_digest": _digest([item, by, answer]),
                }
                if "answer" in pending:
                    _require(data == pending["answer"], "conflict")
                    return
                self._append(db, actor, "mcp.answer", data)
            else:
                release = "sample" in pending
                _require(
                    "answer" in pending
                    and (
                        pending["sample"]["output_digest"]
                        if release
                        else pending["answer"]["answer_digest"]
                    )
                    == body["digest"],
                    "conflict",
                )
                self._append(
                    db,
                    actor,
                    "mcp.release" if release else "mcp.decision",
                    {"call_id": call["id"], "by": by, **body},
                )
                if body["approve"]:
                    db.execute("UPDATE runs SET status='queued' WHERE id=%s", (run_id,))
                else:
                    db.execute("SET LOCAL ROLE polyagent_api")
                    _release(db, run, "cancelled")
                    self._append(db, actor, "run.cancelled", {})
            _require(
                _time_remaining(db, run) and _task_clock(db) < run["approval_until"], "expired"
            )

    def mcp_menu(self, run_id, generation, messages):
        client = self._mcp_client(run_id, generation, messages)
        return mcp_calls.menu(client.review())

    def execute_mcp(self, run_id, generation, call, *, sample=None):
        with self._leased(run_id, generation, boundary=True) as (db, run):
            approval = _approved(db, run)
            _require(
                approval and call == approval["call"] and call["name"] == mcp_calls.NAME, "conflict"
            )
            _tool_authority(db, run, call, prior=approval)
            if receipt := _receipt(db, run, approval):
                return receipt["result"]
            outstanding = _outstanding(db, run_id)
            task = _remote_task(db, run, outstanding) if outstanding else None
            if outstanding:
                _require(
                    task and call.get("tasks") and outstanding["call_id"] == call["id"],
                    "mcp_unresolved",
                )
                mcp_tasks.check(task, _task_clock(db))
            _require(not _expired(db, approval), "expired")
            _capacity(db, run, additional=int("exact_result" not in call))
        client = self._mcp_client(run_id, generation, call)
        args = mcp_calls.Request.model_validate(call["args"])
        entry = mcp_calls.select(client.review(), args)
        if call.get("elicitation"):
            client.input_tool = args.name
        client.roots = bool(call.get("roots"))
        client.sampling = bool(call.get("sampling"))
        _require(
            entry["sha256"] == call["definition_sha256"]
            and args.arguments() == call["arguments"]
            and client.server.identity(call["server"]) == call["identity"],
            "conflict",
        )
        op = {
            "approval_id": approval["id"],
            "digest": approval["digest"],
            "step": approval["step"],
            "call_id": call["id"],
        }

        def admit():
            with self._leased(run_id, generation, boundary=True) as (db, run):
                _require(
                    _approved(db, run) == approval and not _receipt(db, run, approval), "conflict"
                )
                _tool_authority(db, run, call, prior=approval)
                _require(not _outstanding(db, run_id), "mcp_unresolved")
                _require(not _expired(db, approval), "expired")
                _capacity(db, run, additional=int("exact_result" not in call))
                self._append(db, run, "tool.started", op)

        with nullcontext() if task else tool_span(approval):
            if task:
                with self._leased(run_id, generation, boundary=True) as (db, run):
                    _require(
                        _approved(db, run) == approval and _outstanding(db, run_id) == op,
                        "conflict",
                    )
                    _require(not _expired(db, approval), "expired")
                    mcp_tasks.check(task, _task_clock(db))
                    _tool_authority(db, run, call, prior=approval)
                    session = _interaction(db, run, op)
                    _require("sending" not in session or "sent" in session, "mcp_update_unresolved")
                    _require(
                        "sampling" not in session or "release" in session, "mcp_sample_unresolved"
                    )
                key = task["taskId"]
                try:
                    with tool_span(approval, "mcp.tasks.get"):
                        response = client.call("tasks/get", {"taskId": key}, key)
                except mcp_client.PollInterrupted:
                    self._record_task(
                        run_id, generation, approval, op, task, task, interrupted=True
                    )
                    raise mcp_tasks.Waiting from None
                update = mcp_tasks.progress(response, task)
                if task["status"] == "input_required" and "sent" not in session:
                    _require(
                        update["status"] in ("input_required", "failed", "cancelled"),
                        "mcp_task_invalid",
                    )
                if update["status"] == "input_required" and (
                    call.get("elicitation") or call.get("roots") or call.get("sampling")
                ):
                    prompt = mcp_tasks.prompt(response["inputRequests"], client.server, call)
                    output = None
                    if session:
                        output = self._send_answer(
                            run_id,
                            generation,
                            approval,
                            op,
                            task,
                            update,
                            prompt,
                            client,
                            sample,
                            session,
                        )
                        prompt = None
                    self._record_task(
                        run_id, generation, approval, op, update, task, prompt=prompt, output=output
                    )
                    raise mcp_tasks.Waiting
                if update["status"] == "completed":
                    result = mcp_calls.decode(args, entry, response["result"])
                    _require(key not in result["content"], "mcp_task_echo")
                    result["remote_task"] = update
                else:
                    result = {"task": update}
            else:
                result = mcp_calls.dispatch(client, args, entry, admit)
        if "task" in result:
            self._record_task(run_id, generation, approval, op, result["task"], task)
            raise mcp_tasks.Waiting
        with self._leased(run_id, generation, settle=True) as (db, run):
            _require(_approved(db, run) == approval and _outstanding(db, run_id) == op, "conflict")
            _require(not _expired(db, approval), "expired")
            _tool_authority(db, run, call, prior=approval)
            _, rules = authorization.current(db)
            if task:
                now = _task_clock(db)
                mcp_tasks.check(task, now)
                mcp_tasks.check(result["remote_task"], now)
                db.execute("UPDATE runs SET mcp_poll_at=NULL WHERE id=%s", (run_id,))
            actor, labels, _, _ = authorization.context(
                db, rules, run, approval["authority"]["subject"], result
            )
            labels.update(approval["authority"]["results"])
            _require(rules.eligible(actor, labels), "policy_access")
            authorization.remember(
                db, run["session_id"], labels, {mcp_calls.NAME, "@mcp/" + call["server"]}
            )
            result.update(version=call["version"])
            self._append(db, run, "tool.completed", {**op, "result": result})
            return result

    def _send_answer(
        self, run_id, generation, approval, op, task, update, prompt, client, sample, session
    ):
        call = approval["call"]
        sampling = prompt["params"]["mode"] == "sampling"
        generate = sampling and "release" not in session

        def verify(db, run):
            _require(_approved(db, run) == approval and _outstanding(db, run_id) == op, "conflict")
            _require(_remote_task(db, run, op) == task and not _expired(db, approval), "expired")
            now = _task_clock(db)
            mcp_tasks.check(task, now)
            mcp_tasks.check(update, now)
            records = _interaction(db, run, op)
            _require("decision" in records and "sent" not in records, "mcp_update_unresolved")
            item = records["prompt"]
            answer = records["answer"]
            decision = records["decision"]
            by = approval["authority"]["subject"]
            _require(
                all(item[k] == v for k, v in {**op, **prompt}.items())
                and item["taskId"] == task["taskId"]
                and item["server"] == call["server"]
                and answer["by"] == by
                and decision["by"] != by
                and decision["approve"] is True
                and decision["digest"]
                == answer["answer_digest"]
                == _digest([item, by, answer["response"]]),
                "mcp_input_changed",
            )
            _tool_authority(db, run, call, prior=approval, reviewer=decision["by"])
            _, rules = authorization.current(db)
            _clean_input(rules, [item, answer, update])
            if sampling and not generate:
                output = records["sample"]
                release = records["release"]
                _require(
                    release["approve"] is True
                    and release["by"] != by
                    and output["output_digest"]
                    == release["digest"]
                    == _digest([answer["answer_digest"], records["sampling"], output["response"]]),
                    "mcp_input_changed",
                )
                _tool_authority(db, run, call, prior=approval, reviewer=release["by"])
                _clean_input(rules, output["response"])
            return records

        if generate:
            _require(sample and "sampling" not in session, "mcp_sample_unresolved")
            spec = call["sampling"]
            messages = [{"role": "user", "content": spec["messages"][0]["content"]["text"]}]

            def admit(db, run, sent, policy_seq):
                records = verify(db, run)
                _require("sampling" not in records and sent == messages, "mcp_sample_unresolved")
                self._append(
                    db,
                    run,
                    "mcp.sampling",
                    {
                        "call_id": call["id"],
                        "policy_seq": policy_seq,
                        "answer_digest": records["answer"]["answer_digest"],
                        "messages": _digest(sent),
                        "max_tokens": spec["maxTokens"],
                    },
                )

            response = sample(messages, spec["maxTokens"], admit)
            with self._leased(run_id, generation) as (db, run):
                records = verify(db, run)
                _clean_input(authorization.current(db)[1], response)
                _require(task["taskId"] not in json.dumps(response), "mcp_task_echo")
                return {
                    "call_id": call["id"],
                    "response": response,
                    "output_digest": _digest(
                        [records["answer"]["answer_digest"], records["sampling"], response]
                    ),
                }

        def authorize_send():
            with self._leased(run_id, generation, boundary=True) as (db, run):
                _require(verify(db, run).get("sending") == evidence, "conflict")

        with self._leased(run_id, generation, boundary=True) as (db, run):
            records = verify(db, run)
            _require("sending" not in records, "mcp_update_unresolved")
            payload = records["sample"] if sampling else records["answer"]
            evidence = {
                "call_id": op["call_id"],
                "answer_digest": payload["output_digest"] if sampling else payload["answer_digest"],
            }
            self._append(db, run, "mcp.sending", evidence)
        client.authorize = authorize_send
        try:
            with tool_span(approval, "mcp.tasks.update"):
                reply = client.call(
                    "tasks/update",
                    {
                        "taskId": task["taskId"],
                        "inputResponses": {prompt["key"]: payload["response"]},
                    },
                    task["taskId"],
                )
                _require(reply.keys() <= {"resultType", "_meta"}, "mcp_update_unresolved")
        except mcp_client.Unavailable:
            raise StorageError("mcp_update_unresolved") from None
        with self._leased(run_id, generation) as (db, run):
            _require(verify(db, run).get("sending") == evidence, "conflict")
            self._append(db, run, "mcp.sent", evidence)

    def _record_task(
        self,
        run_id,
        generation,
        approval,
        op,
        update,
        prior,
        *,
        interrupted=False,
        prompt=None,
        output=None,
    ):
        call = approval["call"]
        with self._leased(run_id, generation) as (db, run):
            _require(_approved(db, run) == approval and _outstanding(db, run_id) == op, "conflict")
            _require(not _expired(db, approval), "expired")
            _tool_authority(db, run, call, prior=approval)
            _require(_remote_task(db, run, op) == prior and call.get("tasks"), "conflict")
            now = _task_clock(db)
            if prior:
                mcp_tasks.check(prior, now)
            mcp_tasks.check(update, now)
            _, rules = authorization.current(db)
            _require(
                not rules.classify(update) and not ws.SECRET.search(update["taskId"]),
                "policy_access",
            )
            # Never attach one server handle to a second operation, even under another alias.
            data = {
                **op,
                "task": update,
                **({"interrupted": True} if interrupted else {}),
                "server_task": _digest([call["destination"], update["taskId"]]),
            }
            try:
                self._append(db, run, "mcp.progress" if prior else "mcp.created", data)
            except psycopg.errors.UniqueViolation:
                raise StorageError("mcp_duplicate_task") from None
            if update["status"] in ("failed", "cancelled") or (
                update["status"] == "input_required"
                and not (call.get("elicitation") or call.get("roots") or call.get("sampling"))
            ):
                self._stop(db, run, "mcp_task_" + update["status"], {"usage": None})
                return
            # Queue by database time. No worker sleeps on an open connection.
            db.execute(
                """UPDATE runs SET mcp_poll_at=least(deadline, %s::timestamptz,%s::timestamptz,
                clock_timestamp()+%s*interval '1 millisecond') WHERE id=%s""",
                (
                    approval["expires_at"],
                    mcp_tasks.expiry(update),
                    max(1000 if interrupted else 250, min(86400000, update["pollIntervalMs"])),
                    run_id,
                ),
            )
            if prompt:
                _clean_input(rules, prompt)
                item = {
                    **op,
                    **prompt,
                    "untrusted": True,
                    "server_name": rules.mcp[call["server"]].name,
                    "server": call["server"],
                    "destination": call["destination"],
                    "taskId": update["taskId"],
                    "tool": call["args"]["name"],
                }
                self._append(
                    db,
                    run,
                    "mcp.prompt",
                    {**item, "prompt_digest": _digest([run_id, run["session_id"], item])},
                )
            if output:
                self._append(db, run, "mcp.sample", output)
            if prompt or output:
                db.execute(
                    """UPDATE runs SET approval_until=least(%s::timestamptz,%s::timestamptz)
                    WHERE id=%s""",
                    (approval["expires_at"], mcp_tasks.expiry(update), run_id),
                )
                _release(db, run, "awaiting_approval")
                if pause := _pause(db, run):
                    self._confirm_pause(db, {**run, "status": "awaiting_approval"}, pause)
            elif pause := _pause(db, run):
                self._confirm_pause(db, run, pause)
            else:
                _release(db, run, "queued")

    def reap_mcp(self):
        """One best-effort cancellation. Never send credentials from the API process."""
        with self._transaction("worker") as db:
            run = db.execute("""SELECT * FROM runs WHERE status='cancelled' AND mcp_poll_at IS NOT NULL
                AND mcp_cancel IS NULL ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1""").fetchone()
            if not run:
                return False
            run_id = run["id"]
            owner = (run["tenant_id"], run["user_id"])
            _scope(db, owner)
            db.execute("UPDATE runs SET mcp_cancel='unconfirmed' WHERE id=%s", (run_id,))

        def authorize():
            with self._transaction("worker") as db:
                _scope(db, owner)
                row = _run(db, run_id)
                _require(
                    row["status"] == "cancelled"
                    and row["mcp_cancel"] == "unconfirmed"
                    and _event(db, row, "run.cancelled") is not None,
                    "conflict",
                )
                approved = _approved(db, row)
                op = _outstanding(db, run_id)
                _require(
                    approved
                    and op
                    and approved["id"] == op["approval_id"]
                    and approved["digest"] == op["digest"]
                    and not _expired(db, approved)
                    and _time_remaining(db, row),
                    "conflict",
                )
                call = approved["call"]
                state = _remote_task(db, row, op)
                _require(
                    call.get("tasks") and state and state["status"] not in mcp_tasks.TERMINAL,
                    "conflict",
                )
                mcp_tasks.check(state, _task_clock(db))
                _tool_authority(db, row, call, prior=approved)
                return call, state, authorization.current(db)[1]

        try:
            call, state, rules = authorize()
            alias = call["server"]
            client = mcp_client.Discovery(
                alias,
                rules.mcp[alias],
                mcp_client.credential(alias),
                rules.network,
                authorize,
                connection=lambda: self._mcp_connection(rules.mcp[alias], call["version"], run_id),
            )
            client.review()
        except (StorageError, mcp_client.Unavailable):
            status = "blocked"
        else:
            try:
                key = state["taskId"]
                ack = client.call("tasks/cancel", {"taskId": key}, key)
                _require(ack.keys() <= {"resultType", "_meta"}, "mcp_task_invalid")
                authorize()
            except (StorageError, mcp_client.Unavailable):
                return True
            status = "acknowledged"
        with self._transaction("worker") as db:
            _scope(db, owner)
            db.execute(
                "UPDATE runs SET mcp_cancel=%s WHERE id=%s AND mcp_cancel='unconfirmed'",
                (status, run_id),
            )
        return True

    def execute_desktop(self, run_id, generation, call):
        # Commit the one-use dispatch record before any device I/O.
        with self._leased(run_id, generation, boundary=True) as (db, run):
            approval = _approved(db, run)
            _require(
                approval and call == approval["call"] and call["name"] in desktop.TOOLS, "conflict"
            )
            _tool_authority(db, run, call, prior=approval)
            spec = _event(db, run, "run.queued")
            device = self._device(run, spec)
            if receipt := _receipt(db, run, approval):
                return receipt["result"]
            _require(self._desktop_call(db, run, spec, call) == call, "conflict")
            _capacity(db, run)
            op = {
                "approval_id": approval["id"],
                "digest": approval["digest"],
                "step": approval["step"],
                "call_id": call["id"],
            }
            deadline = min(
                run["deadline"], datetime.fromisoformat(approval["expires_at"]), run["lease_until"]
            ).isoformat()
            started = _outstanding(db, run_id)
            if started:
                _require(all(started[k] == v for k, v in op.items()), "conflict")
                deadline = started["deadline"]
            else:
                _require(not _expired(db, approval), "expired")
                self._append(db, run, "tool.started", {**op, "deadline": deadline})

        # Cancellation and pause serialize with dispatch. A reclaimed lease can
        # only query the device journal using the original operation identity.
        with self._leased(run_id, generation, boundary=True) as (db, run):
            _require(
                _approved(db, run) == approval and self._device(run, spec) == device, "conflict"
            )
            if receipt := _receipt(db, run, approval):
                return receipt["result"]
            if not started:
                _tool_authority(db, run, call, prior=approval)
                _require(not _expired(db, approval), "expired")
            request = {
                "scope": device.scope(),
                "run": run_id,
                "action": call["args"].get("action"),
                "session": run["session_id"],
                "approval": approval["id"],
                "digest": approval["digest"],
                "deadline": deadline,
                "control": call.get("control"),
                "before": call.get("before"),
                "expected": call.get("expected"),
            }
            for lookup in [True] if started else [False, True]:
                try:
                    with nullcontext() if lookup else tool_span(approval):
                        reply = desktop.exchange(device, request, lookup=lookup)
                        result = desktop.verify(device, request, reply)
                    break
                except (ValueError, OSError, RecursionError):
                    continue
            else:
                raise StorageError("desktop_unresolved")
            result.update(version=call["version"], reconciled=lookup)
            self._append(db, run, "tool.completed", {**op, "result": result})
            return result

    def execute_read(self, run_id: str, generation: int, call: dict) -> dict:
        with self._leased(run_id, generation, boundary=True) as (db, run):
            approved = _approved(db, run)
            _require(approved and call == approved["call"], "conflict")
            _require(
                call["name"] == "read_document"
                and call["policy"] == self.policy
                and _binding(run, call) == approved["digest"],
                "conflict",
            )
            if run["mode"] == "agent":
                _capacity(db, run, additional=int("exact_result" not in call))
            _task_scope(db, run, _event(db, run, "run.queued"), call)
            receipt = _receipt(db, run, approved)
            if receipt:
                return receipt["result"]
            _tool_authority(db, run, call, prior=approved)
            with tool_span(approved):
                # Never fetch a newer revision into the worker, even to reject it.
                result = db.execute(
                    """SELECT content, version FROM memories
                       WHERE path=%s AND version=%s AND NOT retired
                         AND version=(SELECT max(version) FROM memories WHERE path=%s)
                         AND clock_timestamp() < (SELECT expires_at FROM approvals WHERE id=%s)""",
                    (call["path"], call["version"], call["path"], approved["id"]),
                ).fetchone()
                _require(not _expired(db, approved), "expired")
                _require(result, "conflict")
                _, rules = authorization.current(db)
                if rules:
                    authority = approved["authority"]
                    subject = rules.subject(
                        (run["tenant_id"], run["user_id"]), authority["subject"]
                    )
                    _require(
                        rules.eligible(subject, set(authority["results"]) | rules.classify(result)),
                        "policy_access",
                    )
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

    def reap_guest(self, executor: Executor):
        """Remove an abandoned guest before reclaiming its run. Never trust the caller's IDs."""
        _require(self.workspace_image == executor.image, "conflict")
        with self._transaction("worker") as db:
            abandoned = """SELECT g.* FROM guests g JOIN runs r ON r.id=g.run_id
                  WHERE g.released_at IS NULL AND r.workspace_image=%s
                  AND (r.status<>'running' OR r.lease_until<=clock_timestamp())"""
            if not db.execute(abandoned + " LIMIT 1", (executor.image,)).fetchone():
                return False
            try:
                daemon = executor.daemon_id()
            except ExecutionError as exc:
                raise StorageError(str(exc)) from None
            slot = db.execute(
                abandoned
                + """ AND g.daemon_id=%s ORDER BY g.last_check NULLS FIRST,r.created_at
                    LIMIT 1 FOR UPDATE OF r SKIP LOCKED""",
                (executor.image, daemon),
            ).fetchone()
            if not slot:
                return False
            owner = (slot["tenant_id"], slot["user_id"])
            _scope(db, owner)
            held = db.execute(
                """SELECT 1 FROM guests WHERE run_id=%s AND call_id=%s
                          AND released_at IS NULL FOR UPDATE SKIP LOCKED""",
                (slot["run_id"], slot["call_id"]),
            ).fetchone()
            if not held:
                return False
            # Rotate the queue before attempting cleanup. Even a permanent
            # daemon refusal cannot monopolize subsequent polls.
            advanced = db.execute(
                """UPDATE guests SET last_check=clock_timestamp()
                        WHERE run_id=%s AND call_id=%s AND released_at IS NULL""",
                (slot["run_id"], slot["call_id"]),
            )
            if not advanced.rowcount:
                return False
        # Never hold the run lock during a daemon operation. A late release
        # can close this exact registration. No grant can reopen it.
        with self._transaction("worker", owner) as db:
            locked = db.execute(
                """SELECT 1 FROM guests WHERE run_id=%s AND call_id=%s
                    AND released_at IS NULL FOR UPDATE SKIP LOCKED""",
                (slot["run_id"], slot["call_id"]),
            ).fetchone()
            if not locked:
                return False
            self._reclaim(db, executor, slot)
            return True

    @staticmethod
    def _reclaim(db, executor, slot):
        try:
            executor.reclaim(slot["container_id"], slot["daemon_id"])
        except ExecutionError as exc:
            raise StorageError(str(exc)) from None
        updated = db.execute(
            """UPDATE guests SET released_at=clock_timestamp(),reading='{"status":"reclaimed","resources":null}'
                   WHERE run_id=%s AND call_id=%s""",
            (slot["run_id"], slot["call_id"]),
        )
        _require(updated.rowcount == 1, "conflict")
        db.execute(
            "UPDATE previews SET body=NULL WHERE run_id=%s AND call_id=%s",
            (slot["run_id"], slot["call_id"]),
        )

    def _live_terminal(self, db, run, generation, call_id):
        _require(
            self.workspace_image
            and run["workspace_image"] == self.workspace_image
            and _time_remaining(db, run),
            "conflict",
        )
        _owns_lease(db, run, generation)
        ready = db.execute(
            """SELECT e.data FROM events e JOIN guests g ON g.run_id=e.run_id
            AND g.call_id=e.data->>'call_id'
            WHERE e.kind='terminal.ready' AND e.run_id=%s AND e.generation=%s
            AND g.call_id=%s AND g.released_at IS NULL
            AND g.terminal_until>clock_timestamp()""",
            (run["id"], generation, call_id),
        ).fetchone()
        _require(ready, "conflict")
        return ready["data"]

    def artifact_history(self, owner, session_id, name=None, before=None, limit=20):
        """Keep session sequence cursors local. Use the event time and file ID across sessions."""
        _require(name is None or isinstance(name, str) and artifacts.NAME.fullmatch(name))
        _require(type(limit) is int and 1 <= limit <= 100)
        with self._transaction("api", owner, snapshot=True) as db:
            params = [name, name]
            if session_id is not None:
                _require(before is None or type(before) is int and 0 < before < 2**63)
                _require(
                    db.execute("SELECT 1 FROM sessions WHERE id=%s", (session_id,)).fetchone(),
                    "not_found",
                )
                window = sql.SQL(
                    "AND e.session_id=%s AND (%s::bigint IS NULL OR e.seq<%s) ORDER BY e.seq DESC"
                )
                params.extend([session_id, before, before])
            else:
                window = sql.SQL("ORDER BY e.created_at DESC, a.id DESC")
                if before is not None:
                    cursor = db.execute(
                        """SELECT a.session_id,e.created_at,a.ref FROM artifacts a
                           JOIN events e ON e.id=a.event_id AND e.run_id=a.run_id AND e.session_id=a.session_id
                           WHERE a.id=%s AND (%s::text IS NULL OR a.ref->>'name'=%s)
                           AND e.kind='tool.completed' AND e.data->'result'->'command'->'artifact'=a.ref""",
                        (before, name, name),
                    ).fetchone()
                    _require(
                        cursor
                        and access.permitted(
                            db,
                            sessions=[cursor["session_id"]],
                            content=cursor["ref"],
                            workspace=True,
                        ),
                        "not_found",
                    )
                    window = sql.SQL("AND (e.created_at,a.id)<(%s,%s) ") + window
                    params.extend([cursor["created_at"], before])
            rows = db.execute(
                sql.SQL("""SELECT e.session_id, e.seq, a.event_id, a.run_id, r.status AS run_status,
                          e.data->'result'->'version' AS workspace_version, a.ref,
                          CASE WHEN a.retired_at IS NOT NULL THEN 'retired'
                               WHEN a.expires_at <= now() THEN 'expired'
                               ELSE 'retained' END AS state
                   FROM events e JOIN artifacts a ON a.event_id=e.id AND a.run_id=e.run_id
                   JOIN runs r ON r.id=a.run_id
                   WHERE a.session_id=e.session_id AND e.kind='tool.completed'
                     AND e.data->'result'->'command'->'artifact'=a.ref
                     AND (%s::text IS NULL OR a.ref->>'name'=%s)
                   {} LIMIT %s""").format(window),
                [*params, limit + 1],
            ).fetchall()
            sessions = {row["session_id"] for row in rows}
            if session_id is not None:
                for row in rows:
                    del row["session_id"]
            _require(
                access.permitted(db, sessions=sessions, content=rows, workspace=True),
                "policy_access",
            )
            following = None
            if len(rows) > limit:
                last = rows[limit - 1]
                following = last["seq"] if session_id is not None else last["ref"]["id"]
            return {"items": rows[:limit], "next": following}

    def retire_versions(self, owner, request: artifacts.Retirement, by):
        """Retire the exact reviewed membership in one transaction with the export quota lock."""
        session = None if request.scope == "owner" else request.scope
        with self._transaction("approver", owner) as db:
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,3))", (_digest(owner),))
            rows = db.execute(
                """SELECT id,session_id,ref FROM artifacts
                   WHERE ref->>'name'=%s AND retired_at IS NULL
                     AND (%s::text IS NULL OR session_id=%s) ORDER BY id FOR UPDATE""",
                (request.name, session, session),
            ).fetchall()
            sessions = {row["session_id"] for row in rows}
            _require(
                access.permitted(db, sessions=sessions, content=rows, workspace=True),
                "policy_access",
            )
            ids = sorted(row["id"] for row in rows)
            _require(
                ids and request.digest == _digest([request.scope, request.name, ids]), "conflict"
            )
            result = db.execute(
                """UPDATE artifacts SET retired_by=%s,retired_at=clock_timestamp(),body=NULL
                   WHERE id=ANY(%s) AND retired_at IS NULL""",
                (by, ids),
            )
            _require(result.rowcount == len(ids), "conflict")

    def _artifact(self, db, artifact_id):
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,2))", (artifact_id,))
        return db.execute(
            """SELECT a.ref,a.event_id,a.expires_at FROM artifacts a
              JOIN runs r ON r.id=a.run_id JOIN events e ON e.id=a.event_id AND e.run_id=r.id
              WHERE a.id=%s AND r.status='succeeded' AND e.kind='tool.completed'
              AND e.data->'result'->'command'->'artifact'=a.ref
              AND a.retired_at IS NULL AND a.expires_at>clock_timestamp()""",
            (artifact_id,),
        ).fetchone()

    def grant_artifact(self, owner, artifact_id, grant, by):
        with self._transaction("api", owner) as db:
            # A grant cannot be issued behind a concurrent name-wide retirement.
            db.execute(
                "SELECT pg_advisory_xact_lock_shared(hashtextextended(%s,3))", (_digest(owner),)
            )
            row = self._artifact(db, artifact_id)
            _require(row, "not_found")
            _require(row["ref"]["sha256"] == grant.digest, "conflict")
            db.execute("SET LOCAL ROLE polyagent_approver")
            existing = db.execute(
                """SELECT * FROM artifact_grants WHERE artifact_id=%s AND id=%s""",
                (artifact_id, grant.id),
            ).fetchone()
            if existing:
                _require(
                    existing["approved_by"] == by
                    and existing["viewer"] == grant.viewer
                    and existing["seconds"] == grant.seconds
                    and existing["revoked_at"] is None,
                    "conflict",
                )
                return {"id": grant.id, "expires_at": existing["expires_at"]}
            return db.execute(
                """INSERT INTO artifact_grants
                (tenant_id,user_id,artifact_id,id,viewer,approved_by,classification,seconds,expires_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,least(%s,clock_timestamp()+make_interval(secs=>%s)))
                RETURNING id,expires_at""",
                (
                    *owner,
                    artifact_id,
                    grant.id,
                    grant.viewer,
                    by,
                    grant.classification,
                    grant.seconds,
                    row["expires_at"],
                    grant.seconds,
                ),
            ).fetchone()

    def revoke_artifact(self, owner, artifact_id, grant_id, by):
        with self._transaction("approver", owner) as db:
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,2))", (artifact_id,))
            if grant_id:
                row = db.execute(
                    """UPDATE artifact_grants SET revoked_by=%s, revoked_at=clock_timestamp()
                    WHERE artifact_id=%s AND id=%s AND revoked_at IS NULL RETURNING id""",
                    (by, artifact_id, grant_id),
                ).fetchone()
            else:
                row = db.execute(
                    """UPDATE artifacts SET retired_by=%s,retired_at=clock_timestamp(),body=NULL
                    WHERE id=%s AND retired_at IS NULL RETURNING id""",
                    (by, artifact_id),
                ).fetchone()
            _require(row, "not_found")

    def read_artifact(self, owner, artifact_id, grant_id, viewer):
        with self._transaction("api", owner) as db:
            row = self._artifact(db, artifact_id)
            _require(row, "not_found")
            result = db.execute(
                """SELECT body FROM artifacts a JOIN artifact_grants g ON g.artifact_id=a.id
                WHERE a.id=%s AND g.id=%s AND g.viewer=%s AND g.revoked_at IS NULL
                AND a.retired_at IS NULL AND least(g.expires_at,a.expires_at)>clock_timestamp()""",
                (artifact_id, grant_id, viewer),
            ).fetchone()
            _require(result, "not_found")
            body = result["body"]
            _require(
                sha256(body).hexdigest() == row["ref"]["sha256"]
                and len(body) == row["ref"]["bytes"],
                "conflict",
            )
            _require(
                access.permitted(db, content=[row["ref"], body.decode("utf-8", "replace")]),
                "policy_access",
            )
            return body, row["ref"]

    def grant_preview(self, owner, run_id, request: ws.Preview, by):
        item = {**request.model_dump(), "by": by}
        with self._transaction("api", owner) as db:
            run = _run(db, run_id)
            ready = self._live_terminal(db, run, request.generation, request.call_id)
            _require("head" not in ready, "conflict")
            _require(not _pause(db, run), "conflict")
            previous = db.execute(
                """SELECT data FROM events WHERE run_id=%s AND kind='preview.granted'
                   AND data->>'id'=%s""",
                (run_id, request.id),
            ).fetchone()
            if previous:
                _require(previous["data"] == item, "conflict")
            else:
                count = db.execute(
                    """SELECT count(*) AS total FROM events WHERE run_id=%s AND generation=%s
                    AND kind='preview.granted'""",
                    (run_id, request.generation),
                ).fetchone()
                _require(count["total"] < 16, "conflict")
                self._append(db, {**run, "worker": by}, "preview.granted", item)
                db.execute(
                    """INSERT INTO previews (run_id,session_id,tenant_id,user_id,grant_id,
                    call_id,generation,viewer,port,expires_at,request_id)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,
                    clock_timestamp()+make_interval(secs=>%s),%s)""",
                    (
                        run_id,
                        run["session_id"],
                        *owner,
                        request.id,
                        request.call_id,
                        request.generation,
                        request.viewer,
                        request.port,
                        request.seconds,
                        request.id,
                    ),
                )
        return self._wait_preview(owner, run_id, request.id, request.viewer)

    def revoke_preview(self, owner, run_id, grant_id, by):
        with self._transaction("api", owner) as db:
            run = _run(db, run_id)
            row = db.execute(
                "SELECT revoked_at FROM previews WHERE run_id=%s AND grant_id=%s",
                (run_id, grant_id),
            ).fetchone()
            _require(row, "not_found")
            if row["revoked_at"] is None:
                db.execute(
                    """UPDATE previews SET body=NULL,revoked_at=clock_timestamp()
                        WHERE run_id=%s AND grant_id=%s""",
                    (run_id, grant_id),
                )
                self._append(
                    db, {**run, "worker": by}, "preview.revoked", {"id": grant_id, "by": by}
                )

    def _preview(self, db, run, grant_id, viewer):
        row = db.execute(
            """SELECT *,expires_at>clock_timestamp() AS live,
                      requested_at>clock_timestamp()-interval '4 seconds' AS recent
                FROM previews WHERE run_id=%s AND grant_id=%s AND viewer=%s""",
            (run["id"], grant_id, viewer),
        ).fetchone()
        _require(row, "not_found")
        _require(row["live"] and row["revoked_at"] is None, "expired")
        self._live_terminal(db, run, row["generation"], row["call_id"])
        _require(not _pause(db, run), "conflict")
        _require(row["status"] != "unavailable", "conflict")
        return row

    def read_preview(self, owner, run_id, grant_id, viewer):
        request_id = "read-" + uuid4().hex
        with self._transaction("api", owner) as db:
            run = _run(db, run_id)
            row = self._preview(db, run, grant_id, viewer)
            _require(row["answered"] == row["request_id"] and row["body"] is None, "conflict")
            count = db.execute(
                """SELECT count(*) AS total FROM events WHERE run_id=%s AND generation=%s
                AND kind='preview.read'""",
                (run_id, row["generation"]),
            ).fetchone()
            _require(count["total"] < 32, "conflict")
            db.execute(
                """UPDATE previews SET request_id=%s, requested_at=clock_timestamp()
                    WHERE run_id=%s AND grant_id=%s""",
                (request_id, run_id, grant_id),
            )
            self._append(
                db, {**run, "worker": viewer}, "preview.read", {"id": request_id, "grant": grant_id}
            )
        return self._wait_preview(owner, run_id, grant_id, viewer, request_id)

    def _wait_preview(self, owner, run_id, grant_id, viewer, request_id=None):
        # Release the run lock between observations. Never requeue a lost request.
        end = time.monotonic() + 4
        while time.monotonic() < end:
            with self._transaction("api", owner) as db:
                run = _run(db, run_id)
                page = self._preview(db, run, grant_id, viewer)
                if request_id is None and page["status"] in ("ok", "ready"):
                    return page["expires_at"]
                if request_id:
                    _require(page["request_id"] == request_id, "conflict")
                    if page["answered"] == request_id:
                        _require(page["body"] is not None and page["recent"], "conflict")
                        db.execute(
                            "UPDATE previews SET body=NULL WHERE run_id=%s AND grant_id=%s",
                            (run_id, grant_id),
                        )
                        # Clearing can wait for a concurrent release. Check the
                        # authority and database clock again after acquiring the row.
                        current = self._preview(db, run, grant_id, viewer)
                        _require(current["recent"], "conflict")
                        _require(access.permitted(db, content=page["body"]), "policy_access")
                        return page["body"]
                _require(page["recent"], "conflict")
            time.sleep(0.075)
        raise StorageError("conflict")

    def _next_preview(self, db, run, call_id):
        row = db.execute(
            """SELECT * FROM previews WHERE run_id=%s AND generation=%s AND call_id=%s
               AND revoked_at IS NULL AND expires_at>clock_timestamp()
               AND requested_at>clock_timestamp()-interval '4 seconds'
               AND dispatched IS DISTINCT FROM request_id ORDER BY requested_at LIMIT 1""",
            (run["id"], run["generation"], call_id),
        ).fetchone()
        if not row:
            return None
        grant, request = row["grant_id"], row["request_id"]
        db.execute(
            "UPDATE previews SET dispatched=request_id WHERE run_id=%s AND grant_id=%s",
            (run["id"], grant),
        )
        action = {
            "id": request,
            "grant": grant,
            "port": row["port"],
            "action": "probe" if request == grant else "preview",
        }
        self._append(db, run, "preview.dispatch", {**action, "call_id": call_id})
        return action

    def _preview_result(self, db, run, call_id, page):
        row = db.execute(
            """SELECT grant_id,revoked_at IS NULL AND expires_at>clock_timestamp()
                     AND requested_at>clock_timestamp()-interval '4 seconds' AS live
               FROM previews WHERE run_id=%s AND generation=%s AND call_id=%s
               AND dispatched=%s AND dispatched=request_id AND answered IS DISTINCT FROM dispatched""",
            (run["id"], run["generation"], call_id, page["id"]),
        ).fetchone()
        # An unlogged exchange can disappear on database recovery.
        if not row:
            return
        status = "unavailable"
        body = None
        if row["live"] and not _pause(db, run):
            if row["grant_id"] == page["id"]:
                if page["status"] == "ready":
                    status = "ready"
            elif page["status"] == "ok" and not ws.SECRET.search(page["text"]):
                body = page["text"]
                self._classify_terminal(db, run, body)
                status = "ok"
        db.execute(
            """UPDATE previews SET answered=dispatched,status=%s,body=%s
                WHERE run_id=%s AND grant_id=%s""",
            (status, body, run["id"], row["grant_id"]),
        )
        self._append(
            db,
            run,
            "preview.result",
            {"grant": row["grant_id"], "id": page["id"], "status": status},
        )

    def _check_cell(self, db, run, request, ready):
        if request.action == "stop":
            return
        previous = db.execute(
            """SELECT i.data->>'id' AS id, r.data->>'head' AS head FROM events i
               LEFT JOIN events r ON r.run_id=i.run_id AND r.kind='terminal.cell'
                 AND r.data->>'id'=i.data->>'id'
               WHERE i.run_id=%s AND i.generation=%s AND i.kind='terminal.input'
                 AND i.data->>'call_id'=%s AND i.data->>'action'='cell'
               ORDER BY i.seq DESC LIMIT 1""",
            (run["id"], request.generation, request.call_id),
        ).fetchone()
        if request.action == "interrupt":
            _require(
                previous and previous["id"] == request.target and not previous["head"], "conflict"
            )
        else:
            head = previous["head"] if previous else ready["head"]
            _require(
                head and request.parent == head and request.action in ("cell", "close"), "conflict"
            )

    def _record_cell(self, db, run, call_id, cell):
        source = db.execute(
            """SELECT i.data FROM events i JOIN events a ON a.run_id=i.run_id
               AND a.kind='terminal.ack' AND a.data->>'id'=i.data->>'id'
               AND a.data->>'status'='applied' AND a.data->>'call_id'=i.data->>'call_id'
               WHERE i.run_id=%s AND i.generation=%s AND i.kind='terminal.input'
               AND i.data->>'call_id'=%s AND i.data->>'action'='cell' AND i.data->>'id'=%s""",
            (run["id"], run["generation"], call_id, cell["id"]),
        ).fetchone()
        _require(source, "conflict")
        item = source["data"]
        output = ws.cell_output(cell["payload"], item.get("file"))
        self._append(
            db,
            run,
            "terminal.cell",
            {
                "id": item["id"],
                "call_id": call_id,
                "input_sha256": _digest(item),
                "head": _digest([item, output]),
                "reply": output,
            },
        )

    def terminal_input(self, owner, run_id, request: ws.Control, by):
        try:
            item = {**request.message(), "by": by}
        except ws.WorkspaceError as exc:
            raise StorageError(str(exc)) from None
        with self._transaction("api", owner) as db:
            run = _run(db, run_id)
            current = db.execute(
                """SELECT data FROM events WHERE run_id=%s
                AND kind='terminal.input' AND data->>'id'=%s""",
                (run_id, request.id),
            ).fetchone()
            if current:
                _require(current["data"] == item, "conflict")
                return
            ready = self._live_terminal(db, run, request.generation, request.call_id)
            if "head" in ready:
                self._check_cell(db, run, request, ready)
            else:
                _require(request.action not in ("cell", "close") and not request.target, "conflict")
            _require(request.action == "stop" or not _pause(db, run), "conflict")
            counts = db.execute(
                """SELECT count(*) FILTER(WHERE kind='terminal.input') AS sent,
                count(*) FILTER(WHERE kind IN ('terminal.ack','terminal.withheld')) AS acked FROM events
                WHERE run_id=%s AND generation=%s AND data->>'call_id'=%s""",
                (run_id, request.generation, request.call_id),
            ).fetchone()
            _require(counts["sent"] == counts["acked"] and counts["sent"] < 32, "conflict")
            self._append(db, {**run, "worker": by}, "terminal.input", item)

    def _terminal_ack(self, db, run, call_id, ack):
        if not ack:
            return
        sent = db.execute(
            """SELECT 1 FROM events WHERE run_id=%s AND generation=%s
            AND kind='terminal.dispatch' AND data->>'call_id'=%s AND data->>'id'=%s""",
            (run["id"], run["generation"], call_id, ack["id"]),
        ).fetchone()
        _require(sent, "conflict")
        self._append(db, run, "terminal.ack", {**ack, "call_id": call_id})

    def _classify_terminal(self, db, run, text):
        _, rules = authorization.current(db)
        if rules:
            labels, origins = authorization.provenance(db, rules, run["session_id"])
            labels.update(rules.classify(text))
            labels.add(rules.results.get("open_terminal", rules.legacy))
            authorization.remember(db, run["session_id"], labels, origins | {"open_terminal"})

    def _terminal_handler(self, run_id, generation, call):
        previous = ""
        pid = None
        withheld = False

        def observe(db, run, frame):
            nonlocal previous, pid, withheld
            if "pid" not in frame:
                return
            cells = call["args"]["argv"] == ["python-cells"]
            _require(frame.get("cells", False) is cells, "invalid_receipt")
            if pid is None:
                pid = frame["pid"]
                self._append(
                    db,
                    run,
                    "terminal.ready",
                    {
                        "call_id": call["id"],
                        "pid": pid,
                        "cwd": "/work",
                        "rows": call["args"]["rows"],
                        "columns": call["args"]["columns"],
                        "environment": "python-cells-v1" if cells else "offline-pty-v1",
                        **({"head": _digest([run_id, generation, call])} if cells else {}),
                    },
                )
            _require(frame["pid"] == pid, "conflict")
            if "preview" in frame:
                self._preview_result(db, run, call["id"], frame["preview"])
            self._terminal_ack(db, run, call["id"], frame["ack"])
            if "cell" in frame:
                _require(cells, "invalid_receipt")
                self._record_cell(db, run, call["id"], frame["cell"])
            output = frame.get("stdout", "")
            if not withheld and (output != previous or frame.get("output_withheld")):
                withheld = bool(
                    frame.get("output_withheld") or ws.SECRET.search(output)
                ) or not output.startswith(previous)
                if not withheld:
                    # A marker can straddle successive output frames.
                    self._classify_terminal(db, run, output)
                self._append(
                    db,
                    run,
                    "terminal.output",
                    {
                        "call_id": call["id"],
                        "offset": len(previous),
                        "text": "" if withheld else output[len(previous) :],
                        "withheld": withheld,
                    },
                )
                previous = output

        refresh_at = 0.0

        def handle(frame):
            nonlocal refresh_at
            with self._leased(run_id, generation) as (db, run):
                observe(db, run, frame)
                # A run lease can outlive its serial connection. Only actual
                # terminal frames refresh admission, never a client request.
                now = time.monotonic()
                if "pid" in frame and now >= refresh_at:
                    updated = db.execute(
                        """UPDATE guests SET terminal_until=clock_timestamp()+interval '4 seconds'
                        WHERE run_id=%s AND call_id=%s AND generation=%s AND released_at IS NULL""",
                        (run_id, call["id"], generation),
                    )
                    _require(updated.rowcount == 1, "conflict")
                    refresh_at = now + 1
                row = db.execute(
                    """SELECT i.data FROM events i WHERE i.run_id=%s
                    AND i.kind='terminal.input' AND i.generation=%s AND i.data->>'call_id'=%s
                    AND NOT EXISTS (SELECT 1 FROM events s WHERE s.run_id=i.run_id
                      AND s.kind='terminal.dispatch' AND s.data->>'id'=i.data->>'id')
                    ORDER BY i.seq LIMIT 1""",
                    (run_id, generation, call["id"]),
                ).fetchone()
                if row:
                    control = ws.Control.model_validate(
                        {k: v for k, v in row["data"].items() if k != "by"}
                    )
                    item = control.message()
                    self._append(
                        db, run, "terminal.dispatch", {"call_id": call["id"], "id": control.id}
                    )
                    return {k: v for k, v in item.items() if k not in ("generation", "call_id")}
                return self._next_preview(db, run, call["id"])

        return handle, observe

    def _check_patch(self, run_id, generation, call, executor):
        """The before and after views are disposable. Neither guest can commit an edit."""
        with self._leased(run_id, generation, boundary=True) as (db, run):
            approval = _approved(db, run)
            _require(
                approval
                and approval["call"] == call
                and call["name"] == "workspace_patch"
                and self.workspace_image
                == executor.image
                == call["image"]
                == run["workspace_image"],
                "conflict",
            )
            if _receipt(db, run, approval):
                return
            _tool_authority(db, run, call, prior=approval)
            raw = {k: call[k] for k in ("id", "name", "args", "policy")}
            bound, tree, updated = self._workspace_target(db, run, raw)
            _require(bound == call and updated is not None, "conflict")
            programs = authorization.current(db)[1].patch_hooks
            hook = call["hook"]
            checks = hook.get("checks", [hook])
            owner = (run["tenant_id"], run["user_id"])

        def authorized(db, run):
            _require(_approved(db, run) == approval and not _receipt(db, run, approval), "conflict")
            _require(not _expired(db, approval), "expired")
            _tool_authority(db, run, call, prior=approval)
            _require(
                _snapshot(db, run["session_id"], body=False)
                == {"version": call["version"], "digest": call["workspace_sha256"]},
                "conflict",
            )
            _capacity(db, run, additional=_followup_requests(_event(db, run, "run.queued"), call))

        def phase(name, view, alias):
            program = programs[alias]
            files, argv = program.job(name, call["changes"], view)
            # Retain the identity of an existing single check across a worker upgrade.
            identity = [approval["digest"], name]
            if len(checks) > 1:
                identity.append(alias)
            attempt = _digest(identity)
            evidence = {
                "approval_id": approval["id"],
                "digest": approval["digest"],
                "phase": name,
                "call_id": attempt,
                "input_sha256": sha256(payload(files, argv)).hexdigest(),
            }
            if len(checks) > 1:
                evidence["check"] = alias
            with self._leased(run_id, generation, boundary=True) as (db, run):
                authorized(db, run)
                log = db.execute(
                    """SELECT kind,data FROM events WHERE run_id=%s AND
                    kind IN ('hook.started','hook.checked') AND data->>'call_id'=%s ORDER BY seq""",
                    (run_id, attempt),
                ).fetchall()
                if log:
                    _require(
                        [e["kind"] for e in log] == ["hook.started", "hook.checked"]
                        and log[0]["data"] == evidence
                        and log[1]["data"] == {**evidence, "accepted": True},
                        "hook_unresolved",
                    )
                    return
            deadline = time.monotonic() + program.seconds

            def live(db, run):
                authorized(db, run)
                _require(time.monotonic() < deadline, "hook_timeout")

            def dispatch(container, daemon):
                with self._leased(run_id, generation, boundary=True) as (db, run):
                    live(db, run)
                    db.execute(
                        """INSERT INTO guests(run_id,session_id,tenant_id,user_id,call_id,
                        generation,container_id,daemon_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                        (run_id, run["session_id"], *owner, attempt, generation, container, daemon),
                    )
                    self._append(db, run, "hook.started", evidence)

                def released(reading=None):
                    with self._transaction("worker", owner) as db:
                        db.execute(
                            """UPDATE guests SET released_at=clock_timestamp(),reading=%s
                            WHERE run_id=%s AND call_id=%s AND generation=%s AND container_id=%s AND released_at IS NULL""",
                            (
                                Jsonb(reading) if reading else None,
                                run_id,
                                attempt,
                                generation,
                                container,
                            ),
                        )

                return released

            def active():
                with self._leased(run_id, generation) as (db, run):
                    live(db, run)

            observed = executor.run(files, argv, before_start=dispatch, check=active)
            passed = (
                observed.get("input_sha256") == evidence["input_sha256"]
                and observed.get("image") == call["image"]
                and observed.get("status") == "exited"
                and type(observed.get("code")) is int
                and observed["code"] == 42
                and not observed.get("output_withheld")
                and "export_stdout_sha256" not in observed
                and observed.get("stdout_truncated") is False
                and observed.get("stderr_truncated") is False
                and observed.get("stdout") == observed.get("stderr") == ""
            )
            with self._leased(run_id, generation) as (db, run):
                live(db, run)
                _require(
                    db.execute(
                        """SELECT 1 FROM guests WHERE run_id=%s AND call_id=%s
                    AND generation=%s AND released_at IS NOT NULL""",
                        (run_id, attempt, generation),
                    ).fetchone(),
                    "hook_unresolved",
                )
                self._append(db, run, "hook.checked", {**evidence, "accepted": passed})
            _require(passed, "hook_rejected")

        try:
            for name, view in (("before", tree), ("after", updated)):
                for check in checks:
                    phase(name, view, check["name"])
        except ExecutionError as exc:
            raise StorageError(str(exc)) from None

    def execute_workspace(self, run_id, generation, call, executor: Executor):
        """One atomic observation or edit, or one non-replayable offline launch."""
        if call.get("hook"):
            self._check_patch(run_id, generation, call, executor)
        with self._leased(run_id, generation, boundary=True) as (db, run):
            approved = _approved(db, run)
            _require(
                approved
                and call == approved["call"]
                and call["name"] in ws.TOOLS
                and call["policy"] == ws.POLICY
                and self.workspace_image == executor.image == call["image"]
                and call["image"] == run["workspace_image"],
                "conflict",
            )
            request = _event(db, run, "run.queued")
            slot = _task_scope(db, run, request, call)
            receipt = _receipt(db, run, approved)
            if receipt:
                if "repair" in request:
                    _tool_authority(db, run, call, prior=approved)
                return receipt["result"]
            started = db.execute(
                """SELECT 1 FROM events WHERE run_id=%s AND kind='tool.started'
                        AND data->>'call_id'=%s""",
                (run_id, call["id"]),
            ).fetchone()
            _require(not started, "command_unresolved")
            _tool_authority(db, run, call, prior=approved)
            _capacity(db, run, additional=_followup_requests(request, call))
            _require(not _expired(db, approved), "expired")
            raw = {key: call[key] for key in ("id", "name", "args", "policy")}
            bound, tree, updated = self._workspace_target(db, run, raw)
            _require(bound == call, "conflict")
            operation = {
                "approval_id": approved["id"],
                "call_id": call["id"],
                "digest": approved["digest"],
                "step": approved["step"],
            }
            result = {"version": call["version"]}
            if slot:
                result["check"] = slot
            collecting = call["name"] == "workspace_collect"
            uploading = call["name"] == "workspace_upload"
            browsing = (
                uploading
                or collecting
                or call["name"] in ("workspace_browser", "workspace_interact")
            )
            if not browsing and call["name"] not in ("run_command", "open_terminal"):
                with tool_span(approved):
                    if updated is not None:
                        result["published"] = _publish(
                            db,
                            (run["tenant_id"], run["user_id"]),
                            run["session_id"],
                            updated,
                            call["version"],
                        )
                        if call.get("hook"):
                            stored = _snapshot(db, run["session_id"])
                            _require(
                                stored["version"] == call["version"] + 1
                                and stored["digest"] == call["next_sha256"]
                                and stored["files"] == updated,
                                "conflict",
                            )
                    elif call["name"] == "read_output":
                        result.update(
                            _requested_page(db, run, _event(db, run, "run.queued"), call["args"])
                        )
                    else:
                        result.update(ws.observe(tree, call["name"], call["args"]))
                    try:
                        result["content"] = ws.content(result)
                    except ws.WorkspaceError as exc:
                        raise StorageError(str(exc)) from None
                    self._append(db, run, "tool.completed", {**operation, "result": result})
                    _require(not _expired(db, approved), "expired")
                    return result

        # Provision without a database lock. Authorize again immediately before boot.
        def dispatch(container, daemon):
            with self._leased(run_id, generation, boundary=True) as (db, run):
                _require(_approved(db, run) == approved, "conflict")
                _procedure_scope(db, run, _event(db, run, "run.queued"))
                _tool_authority(db, run, call, prior=approved)
                snapshot = _snapshot(db, run["session_id"], body=False)
                _require(
                    snapshot["version"] == call["version"]
                    and snapshot["digest"] == call["workspace_sha256"],
                    "conflict",
                )
                _capacity(db, run, additional=_followup_requests(request, call))
                owner = (run["tenant_id"], run["user_id"])
                db.execute(
                    """INSERT INTO guests(run_id,session_id,tenant_id,user_id,call_id,
                           generation,container_id,daemon_id) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (run_id, run["session_id"], *owner, call["id"], generation, container, daemon),
                )
                self._append(
                    db, run, "tool.started", {**operation, "input_sha256": call["input_sha256"]}
                )
                _require(not _expired(db, approved), "expired")

            def released(reading=None):
                # A late cleanup can free this slot after cancellation. It
                # cannot advance the run or authorize another operation.
                with self._transaction("worker", owner) as db:
                    db.execute(
                        """UPDATE guests SET released_at=clock_timestamp(),reading=%s WHERE run_id=%s
                          AND call_id=%s AND generation=%s AND container_id=%s AND released_at IS NULL""",
                        (
                            Jsonb(reading) if reading else None,
                            run_id,
                            call["id"],
                            generation,
                            container,
                        ),
                    )
                    db.execute(
                        "UPDATE previews SET body=NULL WHERE run_id=%s AND call_id=%s",
                        (run_id, call["id"]),
                    )

            return released

        def active():
            with self._leased(run_id, generation) as (db, run):
                _tool_authority(db, run, call, prior=approved)

        @contextmanager
        def control_guard(control):
            # The controller calls back only when its pipe is writable. Keep
            # the same run lock used by cancellation and revocation through handoff.
            with self._leased(run_id, generation) as (db, run):
                if control["action"] != "stop":
                    reviewer = None
                    if control["action"] not in ("probe", "preview"):
                        # The live stream can gain a restriction while input waits.
                        source = db.execute(
                            """SELECT data->>'by' AS actor FROM events WHERE run_id=%s
                            AND generation=%s AND kind='terminal.input' AND data->>'call_id'=%s
                            AND data->>'id'=%s""",
                            (run_id, generation, call["id"], control["id"]),
                        ).fetchone()
                        _require(source and source["actor"], "conflict")
                        reviewer = source["actor"]
                    _tool_authority(db, run, call, prior=approved, reviewer=reviewer)
                if control["action"] not in ("probe", "preview"):
                    allowed = control["action"] == "stop" or not _pause(db, run)
                    if not allowed:
                        self._append(
                            db,
                            run,
                            "terminal.withheld",
                            {"call_id": call["id"], "id": control["id"], "reason": "pausing"},
                        )
                    quota = allowed and control["action"] in ("cpu", "memory")
                    if quota:
                        self._live_terminal(db, run, generation, call["id"])
                    yield allowed
                    if quota:
                        field = "millicpus" if control["action"] == "cpu" else "memory_mib"
                        # Only acknowledge a verified host update, in the same
                        # transaction as the final authority and pause checks.
                        self._append(
                            db,
                            run,
                            "terminal.ack",
                            {
                                "id": control["id"],
                                "call_id": call["id"],
                                "status": "applied",
                                field: control[field],
                            },
                        )
                    return
                allowed = db.execute(
                    """SELECT 1 FROM previews WHERE run_id=%s AND generation=%s AND call_id=%s
                       AND grant_id=%s AND dispatched=%s AND dispatched=request_id AND port=%s
                       AND revoked_at IS NULL AND expires_at>clock_timestamp()
                       AND requested_at>clock_timestamp()-interval '4 seconds'""",
                    (
                        run_id,
                        generation,
                        call["id"],
                        control["grant"],
                        control["id"],
                        control["port"],
                    ),
                ).fetchone()
                yield bool(allowed) and not _pause(db, run)

        interactive = call["name"] == "open_terminal"
        options = {}
        if browsing:
            navigation = call.get("browser", call["args"])
            if collecting or uploading:
                kind = uploads if uploading else collection
                tree = kind.select(tree, call["args"])
            else:
                tree = ws.browser_files(tree, navigation)
            options = {"browser": navigation}
        if interactive:
            control, finish_terminal = self._terminal_handler(run_id, generation, call)
            options = {
                "screen": (call["args"]["rows"], call["args"]["columns"]),
                "handle": control,
                "control_guard": control_guard,
            }
        try:
            with tool_span(approved):
                command = executor.run(
                    tree, call["args"].get("argv"), before_start=dispatch, check=active, **options
                )
        except ExecutionError as exc:
            raise StorageError(str(exc)) from None
        _require(
            command["input_sha256"] == call["input_sha256"] and command["image"] == call["image"],
            "invalid_receipt",
        )
        body = None
        if browsing:
            try:
                if uploading:
                    command = uploads.receipt(command, tree, call["args"])
                elif collecting:
                    command, body = collection.receipt(command, tree, call["args"])
                else:
                    command = ws.browser_receipt(command, navigation, call["id"])
            except ws.WorkspaceError as exc:
                raise StorageError(str(exc)) from None
        if any(ws.SECRET.search(command.get(key, "")) for key in ("stdout", "stderr")):
            command = {k: v for k, v in command.items() if k not in ("stdout", "stderr")}
            command["output_withheld"] = True
        if call["name"] == "run_command" and call["args"]["argv"][0] == "python-export":
            body = artifacts.extract(call["args"]["argv"][1], command)
        result["command"] = command
        if call["name"] == "run_command" and (refs := ws.output_files(command, approved["step"])):
            result["output_files"] = refs
        try:
            visible = result
            if browsing:
                visible = {**result, "command": {k: v for k, v in command.items() if k != "screen"}}
            if interactive:
                visible = {
                    **result,
                    "command": {
                        k: v
                        for k, v in command.items()
                        if k not in ("stdout", "stderr", "ack", "unconfirmed_cell")
                        # Keep the warning. False describes the private capture,
                        # not whether the program produced any text.
                        and not (k == "stdout_truncated" and v is False)
                    },
                }
                visible["command"]["transcript_visibility"] = "owner_only"
                if command.get("status") == "signalled":
                    visible["command"]["signal_origin"] = "unknown_self_or_external"
                if command.get("cells"):
                    visible["command"]["cell_unconfirmed"] = bool(command["unconfirmed_cell"])
            result["content"] = ws.content(visible)
        except ws.WorkspaceError as exc:
            raise StorageError(str(exc)) from None
        with self._leased(run_id, generation, settle=True) as (db, run):
            _require(_approved(db, run) == approved, "conflict")
            closed = db.execute(
                """SELECT 1 FROM guests WHERE run_id=%s AND call_id=%s
                                  AND generation=%s AND released_at IS NOT NULL""",
                (run_id, call["id"], generation),
            ).fetchone()
            _require(closed, "guest_cleanup_pending")
            started = db.execute(
                """SELECT data FROM events WHERE run_id=%s AND kind='tool.started'
                     AND data->>'call_id'=%s AND generation=%s""",
                (run_id, call["id"], generation),
            ).fetchone()
            _require(
                started and started["data"] == {**operation, "input_sha256": call["input_sha256"]},
                "conflict",
            )
            if interactive:
                finish_terminal(db, run, command)
            owner = (run["tenant_id"], run["user_id"])
            if body:
                db.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s,3))", (_digest(owner),)
                )
                used = db.execute(
                    """SELECT coalesce(sum(size),0) AS used FROM artifacts
                    WHERE tenant_id=%s AND user_id=%s AND retired_at IS NULL""",
                    owner,
                ).fetchone()["used"]
                if used + len(body) > artifacts.OWNER_BYTES:
                    body = None
                    command.pop("artifact")
                    command.update(status="artifact_error", reason="storage_limit")
                    result["content"] = ws.content(
                        {k: v for k, v in result.items() if k in ("command", "version", "check")}
                    )
            self._append(db, run, "tool.completed", {**operation, "result": result})
            if body:
                ref = command["artifact"]
                db.execute(
                    """INSERT INTO artifacts(id,tenant_id,user_id,session_id,run_id,event_id,ref,size,body)
                    VALUES (%s,%s,%s,%s,%s,(SELECT id FROM events WHERE run_id=%s
                        AND kind='tool.completed' AND data->>'call_id'=%s),%s,%s,%s)""",
                    (
                        ref["id"],
                        *owner,
                        run["session_id"],
                        run_id,
                        run_id,
                        call["id"],
                        Jsonb(ref),
                        len(body),
                        body,
                    ),
                )
        return result

    def return_command(self, run_id: str, generation: int) -> None:
        """Hand a committed receipt back to the agent without another model request."""
        with self._leased(run_id, generation, boundary=True) as (db, run):
            approval = _approved(db, run)
            _require(
                approval
                and approval["id"] == run["background_approval"]
                and _receipt(db, run, approval),
                "conflict",
            )
            self._append(
                db,
                run,
                "command.returned",
                {"approval_id": approval["id"], "call_id": approval["call"]["id"]},
            )
            db.execute(
                """UPDATE runs SET status='queued', worker=NULL, lease_until=NULL,
                       background_approval=NULL WHERE id=%s""",
                (run_id,),
            )

    def finish(
        self,
        run_id: str,
        generation: int,
        result: str | None,
        usage: int | None,
        *,
        usage_partial: bool = False,
    ) -> None:
        tokens = _usage(usage, usage_partial)
        with self._leased(run_id, generation) as (db, run):
            _capacity(db, run, additional=0)
            request = _event(db, run, "run.queued")
            if "exact_result" in request:
                result = _exact_value(db, run, request)
            if "repair" in request:
                _check_context_version(request, authorization.current(db)[0])
            else:
                _require(isinstance(result, str) and "\x00" not in result)
            if approved := _approved(db, run):
                _require(_receipt(db, run, approved), "conflict")
            if steps := request.get("required_steps"):
                receipts = _completed(db, run)
                steps = _expand_pages(steps, receipts)
                if len(steps) != len(receipts) or any(
                    step != {"tool": call["name"], "args": _arguments(call)}
                    or not ws.observed_step(call["name"], receipt["result"])
                    for step, (call, receipt, _) in zip(steps, receipts, strict=True)
                ):
                    self._stop(db, run, "required_step_missing", tokens)
                    return
            if _read_evidence(db, run)["missing"]:
                self._append(db, run, "run.failed", {"error": "required_read_missing", **tokens})
                _release(db, run, "failed")
                return
            checks = _checks(db, run)
            if checks:
                revision = _snapshot(db, run["session_id"], body=False)
                _require(
                    checks[0]["revision"] == revision["version"]
                    and checks[0]["digest"] == revision["digest"],
                    "conflict",
                )
                if any(c["status"] != "passed" for c in checks):
                    self._stop(db, run, "required_check_failed", tokens)
                    return
                if "repair" in request:
                    result = f"Check passed on workspace revision {revision['version']}."
            answer = {"result": result, **tokens}
            if "exact_result" in request:
                answer["untrusted"] = True
            _procedure_scope(db, run, request)
            if (
                "workspace_guide" in request
                or "continuity_version" in request
                or "patch_hook" in request
            ):
                _check_context_version(request, authorization.current(db)[0])
            if request.get("planning"):
                try:
                    draft = Draft.parse_answer(result)
                except (ValueError, RecursionError):
                    self._stop(db, run, "invalid_plan", tokens)
                    return
                digest = _digest([run_id, run["request_digest"], draft])
                answer["draft"] = {**draft, "digest": digest}
            deferred = _event(db, run, "answer.deferred")
            _require(not deferred or deferred == answer, "conflict")
            if pause := _pause(db, run):
                if not deferred:
                    self._append(db, run, "answer.deferred", answer)
                self._confirm_pause(db, run, pause)
                return
            self._append(db, run, "run.succeeded", answer)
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
        with self._leased(run_id, generation, enforce_time=False) as (db, run):
            if not _time_remaining(db, run):
                error = "time_limit"
            elif (_meter(db, run)["reported_tokens"] or 0) > _limits(db, run).tokens:
                error = "token_limit"
            self._stop(db, run, error, tokens)

    def _stop(self, db, run, error, tokens):
        if error in LIMIT_ERRORS:
            data = {"error": error, **_meter(db, run)}
            if run["plan_id"]:
                data["plan_budget"] = _budget(db, run["plan_id"])
            self._append(db, run, "limit.exceeded", data)
        self._append(db, run, "run.failed", {"error": error, **tokens})
        _release(db, run, "failed")
