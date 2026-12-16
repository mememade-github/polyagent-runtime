"""Human review of memory changes derived from a specific completed answer."""

import re
from hashlib import sha256
from typing import Literal

from psycopg.types.json import Jsonb
from pydantic import Field, model_validator

from . import access, authorization
from . import workspace as ws
from .storage import (
    _check_context_version,
    _completed,
    _digest,
    _memory_lock,
    _path,
    _require,
)


class Change(authorization.Record):
    event_id: str = Field(pattern="^[a-f0-9-]{36}$")
    operation: Literal["create", "replace", "insert", "retire", "rename", "withdraw"]
    path: str | None = None
    if_version: int | None = Field(default=None, ge=0, le=2147483646)
    text: str | None = Field(default=None, min_length=1, max_length=8192)
    offset: int | None = Field(default=None, ge=0, le=8192)
    target: str | None = None

    @model_validator(mode="after")
    def shape(self):
        op = self.operation
        if op == "withdraw":
            if self.model_fields_set != {"event_id", "operation"}:
                raise ValueError("source_only")
            return self
        if not self.path or self.if_version is None or (op == "create") != (self.if_version == 0):
            raise ValueError("path_version")
        if (op == "insert") != (self.offset is not None) or (op == "rename") != (
            self.target is not None
        ):
            raise ValueError("unexpected_input")
        if op in ("retire", "rename") and self.text is not None:
            raise ValueError("unexpected_text")
        return self


class Review(authorization.Record):
    approve: bool
    digest: str = Field(pattern="^[0-9a-f]{64}$")


def _latest(db, path):
    return db.execute(
        """SELECT path,version,content,handling,sources,retired,author
           FROM memories WHERE path=%s ORDER BY version DESC LIMIT 1""",
        (path,),
    ).fetchone()


def _classes(rules, actor, path):
    _path(path)
    labels = rules.document_labels(path) | rules.classify(path)
    _require(rules.eligible(actor, labels | {actor.initial}), "policy_access")
    return labels


def _dependencies(db, rules, version, event_id, labels, proposed):
    """Follow only selected summaries, sent history and completed document reads."""
    unavailable = authorization.unavailable(db, rules)
    pending = [event_id]
    visited = set()
    sources = set()
    while pending:
        entry = pending.pop()
        if entry in visited:
            continue
        visited.add(entry)
        run = db.execute(
            """SELECT q.run_id AS id,q.session_id,q.tenant_id,q.user_id,q.data,coalesce(s.data->>'result','') AS answer FROM events s
               JOIN events q ON q.run_id=s.run_id AND q.kind='run.queued'
               WHERE s.id=%s AND s.kind IN
               ('run.succeeded','run.failed','run.cancelled','approval.expired','approval.rejected')""",
            (entry,),
        ).fetchone()
        _require(run, "memory_changed")
        labels.update(authorization.provenance(db, rules, run["session_id"])[0])
        sources.add(entry)
        for attempt in db.execute(
            "SELECT history_ids FROM model_attempts WHERE run_id=%s AND dispatch_at IS NOT NULL",
            (run["id"],),
        ):
            _require(attempt["history_ids"] is not None, "memory_changed")
            pending.extend(attempt["history_ids"])
        request = run["data"]
        _check_context_version(request, version)
        if pin := request.get("procedure"):
            pending.extend(pin["outcomes"])
        for key in request.get("summaries", {}):
            predecessor = request["prerequisites"][key]["run_id"]
            prior = db.execute(
                "SELECT id FROM events WHERE run_id=%s AND kind='run.succeeded'", (predecessor,)
            ).fetchone()
            _require(prior, "memory_changed")
            pending.append(prior["id"])
        for call, _, _ in _completed(db, run):
            if call["name"] == "read_document":
                row = _latest(db, call["path"])
                _require(
                    call["path"] not in unavailable
                    and row
                    and row["version"] == call["version"]
                    and not row["retired"],
                    "memory_changed",
                )
                sources.update(row["sources"])
                labels.update(row["handling"])
                labels.update(rules.classify(row["content"]))
        # A page discloses names even without a read. Only an explicit
        # reference associates a saved answer with an indexed source.
        mentioned = set(
            re.findall(
                r"(?<![a-zA-Z0-9_-])[a-zA-Z0-9_-]{1,64}\.txt(?![a-zA-Z0-9_-])",
                run["answer"] + "\n" + proposed,
            )
        )
        for item in request.get("memory_index", {}).get("items", []):
            row = _latest(db, item["path"])
            _require(
                item["path"] not in unavailable
                and row
                and row["version"] == item["version"]
                and not row["retired"],
                "memory_changed",
            )
            if item["path"].rsplit("/", 1)[1] in mentioned or (
                "number" in item and f"[[{item['number']}|" in run["answer"] + "\n" + proposed
            ):
                sources.update(row["sources"])
                labels.update(row["handling"])
    _require(
        not db.execute(
            "SELECT 1 FROM memory_decisions WHERE withdrawn=ANY(%s)", (list(sources),)
        ).fetchone(),
        "memory_changed",
    )
    return list(sources)


def _preview(db, owner, run_id, author, spec):
    version, rules = authorization.current(db)
    subject = rules and rules.subject(owner, author)
    _require(subject and not subject.channel, "policy_access")
    src = db.execute(
        """SELECT s.session_id,s.seq,s.data->>'result' AS answer,q.data->>'recipient' AS requester
            FROM events s JOIN events q ON q.run_id=s.run_id AND q.kind='run.queued'
            WHERE s.id=%s AND s.run_id=%s AND s.kind='run.succeeded' AND NOT q.data ? 'exact_result'""",
        (spec.event_id, run_id),
    ).fetchone()
    _require(src, "not_found")
    _require(src["requester"] == author, "policy_access")
    sid = src["session_id"]
    labels, origins = authorization.provenance(db, rules, sid)
    labels.update([subject.initial])
    _require(rules.eligible(subject, labels), "policy_access")
    _require(
        not db.execute(
            "SELECT 1 FROM memory_decisions WHERE withdrawn=%s", (spec.event_id,)
        ).fetchone(),
        "conflict",
    )
    if spec.text is not None:
        _require("\0" not in spec.text and not ws.SECRET.search(spec.text))
    op = spec.operation
    changes = []

    def authorized(path):
        labels.update(_classes(rules, subject, path))
        prior = _latest(db, path)
        if prior:
            labels.update(prior["handling"])
            labels.update(rules.classify(prior["content"]))
        _require(
            rules.eligible(subject, labels) and access.permitted(db, extra=labels), "policy_access"
        )
        return prior

    def record(path, prior, content, sources):
        if content is not None:
            _require(
                0 < len(content) <= 8192 and "\x00" not in content and not ws.SECRET.search(content)
            )
            labels.update(rules.classify(content))
        changes.append(
            {
                "path": path,
                "version": prior["version"] + 1 if prior else 1,
                "before": prior["content"] if prior else None,
                "previous_author": prior["author"] if prior else None,
                "after": content,
                "sources": sorted(set(sources)),
            }
        )

    if op == "withdraw":
        rows = db.execute(
            """SELECT path,version,content,handling,sources,retired,author
                 FROM memories m WHERE %s=ANY(m.sources) AND NOT m.retired
                   AND NOT EXISTS(SELECT FROM memories newer WHERE newer.path=m.path AND newer.version>m.version)
                 ORDER BY path""",
            (spec.event_id,),
        ).fetchall()
        for row in rows:
            authorized(row["path"])
            record(row["path"], row, None, row["sources"])
    else:
        prior = authorized(spec.path)
        _require(
            (not prior and not spec.if_version)
            or (prior and not prior["retired"] and prior["version"] == spec.if_version),
            "conflict",
        )
        data = spec.text if spec.text is not None else src["answer"]
        sources = _dependencies(db, rules, version, spec.event_id, labels, data)
        if op in ("insert", "rename", "retire"):
            sources.extend(prior["sources"])
        if op == "insert":
            _require(spec.offset <= len(prior["content"]))
            data = prior["content"][: spec.offset] + data + prior["content"][spec.offset :]
        record(spec.path, prior, None if op in ("retire", "rename") else data, sources)
        if op == "rename":
            _require(
                rules.document_projects.get(spec.target) == rules.document_projects.get(spec.path),
                "policy_access",
            )
            _require(not authorized(spec.target), "conflict")
            record(spec.target, None, prior["content"], sources)
    body = {
        "author": author,
        "session_id": sid,
        "run_id": run_id,
        "source_seq": src["seq"],
        "policy": version,
        "request": spec.model_dump(exclude_none=True),
        "changes": changes,
        "origins": sorted(origins),
    }
    labels.update(rules.classify(body))
    _require(
        rules.eligible(subject, labels) and access.permitted(db, extra=labels), "policy_access"
    )
    body["handling"] = sorted(labels)
    return _digest([owner, body]), body


def propose(store, caller, run_id, spec):
    owner = caller.owner
    with store._transaction("api", owner) as db:
        _memory_lock(db, owner)
        digest, body = _preview(db, owner, run_id, caller.id, spec)
        db.execute(
            """INSERT INTO memory_changes
            (id,tenant_id,user_id,run_id,session_id,event_id,author,policy,handling,proposal)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT DO NOTHING""",
            (
                digest,
                *owner,
                run_id,
                body["session_id"],
                spec.event_id,
                caller.id,
                body["policy"],
                body["handling"],
                Jsonb(body),
            ),
        )
        return {"id": digest, "proposal": body}


def _load(db, caller, run_id, change_id):
    row = db.execute(
        """SELECT c.proposal,d.reviewer,d.accepted
            FROM memory_changes c LEFT JOIN memory_decisions d ON d.change_id=c.id
            WHERE c.id=%s AND c.run_id=%s""",
        (change_id, run_id),
    ).fetchone()
    _require(row, "not_found")
    body = row["proposal"]
    _require(_digest([caller.owner, body]) == change_id, "conflict")
    _, rules = authorization.current(db)
    subject = rules and rules.subject(caller.owner, caller.id)
    _require(subject and not subject.channel, "policy_access")
    labels = set(body["handling"])
    for change in body["changes"]:
        labels.update(_classes(rules, subject, change["path"]))
    _require(access.permitted(db, extra=labels, content=body), "policy_access")
    return row


def origin(store, caller, path):
    with store._transaction("api", caller.owner, snapshot=True) as db:
        _path(path)
        _require(
            path not in authorization.unavailable(db, authorization.current(db)[1]), "not_found"
        )
        row = db.execute(
            """SELECT m.version,m.author,m.source_id,m.change_id,m.handling,m.content,
                      floor(extract(epoch FROM m.created_at)*1000)::bigint AS created_ms,
                      c.run_id,c.session_id,c.proposal->'source_seq' AS source_seq,d.reviewer
               FROM memories m LEFT JOIN memory_changes c ON c.id=m.change_id
                 LEFT JOIN memory_decisions d ON d.change_id=m.change_id
               WHERE m.path=%s AND NOT m.retired
                 AND m.version=(SELECT max(version) FROM memories WHERE path=%s)""",
            (path, path),
        ).fetchone()
        _require(row, "not_found")
        _require(access.permitted(db, extra=row["handling"], content=row), "policy_access")
        if row["change_id"]:
            _require(access.permitted(db, sessions=[row["session_id"]]), "policy_access")
            _load(db, caller, row["run_id"], row["change_id"])
        return {k: v for k, v in row.items() if k not in {"handling", "content"}}


def inspect(store, caller, run_id, change_id):
    with store._transaction("api", caller.owner, snapshot=True) as db:
        return {"id": change_id, **_load(db, caller, run_id, change_id)}


def decide(store, caller, run_id, change_id, decision):
    owner = caller.owner
    _require(caller.approve, "policy_reviewer")
    _require(decision.digest == change_id, "conflict")
    with store._transaction("api", owner) as db:
        _memory_lock(db, owner, write=True)
        row = _load(db, caller, run_id, change_id)
        body = row["proposal"]
        version, rules = authorization.current(db)
        subject = rules.subject(owner, caller.id)
        _require(subject.approve and caller.id != body["author"], "policy_reviewer")
        if row["reviewer"] is not None:
            _require(
                row["reviewer"] == caller.id and row["accepted"] == decision.approve, "conflict"
            )
            return
        withdrawn = None
        if decision.approve:
            _require(version == body["policy"], "policy_changed")
            spec = Change.model_validate(body["request"])
            digest, _ = _preview(db, owner, run_id, body["author"], spec)
            _require(digest == change_id, "conflict")
            if spec.operation == "withdraw":
                withdrawn = spec.event_id
            for edit in body["changes"]:
                value = edit["after"] or ""
                wrote = db.execute(
                    """INSERT INTO memories
                        (tenant_id,user_id,path,content,version,retired,author,content_hash,source_id,policy_version,handling,change_id,sources)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT DO NOTHING""",
                    (
                        *owner,
                        edit["path"],
                        value,
                        edit["version"],
                        edit["after"] is None,
                        body["author"],
                        sha256(value.encode()).hexdigest(),
                        spec.event_id,
                        store.policy,
                        body["handling"],
                        change_id,
                        edit["sources"],
                    ),
                )
                _require(wrote.rowcount == 1, "conflict")
        db.execute("SET LOCAL ROLE polyagent_approver")
        db.execute(
            """INSERT INTO memory_decisions
               (tenant_id,user_id,change_id,reviewer,accepted,withdrawn)
               VALUES (%s,%s,%s,%s,%s,%s)""",
            (*owner, change_id, caller.id, decision.approve, withdrawn),
        )
        db.execute("SET LOCAL ROLE polyagent_api")
