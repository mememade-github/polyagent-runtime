"""Signed device submissions, timed service work and recipient-scoped delivery."""

import json
from datetime import datetime
from hashlib import sha256
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from psycopg.types.json import Jsonb
from pydantic import Field, model_validator

from . import authorization
from .authorization import Name, Record
from .storage import Limits, StorageError, _digest, _require, _validate_upload
from .vision import Frame
from .voice import Caption, Listen, Playback


class Work(Record):
    prompt: str = Field(min_length=1, max_length=4096)
    files: dict[str, str] = Field(default_factory=dict, max_length=128)


class Message(Work):
    kind: Literal["direct"]
    message: Name


class Event(Work):
    kind: Literal["event"]
    message: Name
    issued: int = Field(ge=0, le=4102444800)
    expires: int = Field(ge=0, le=4102444800)

    @model_validator(mode="after")
    def valid_window(self):
        if self.message.startswith("s.") or self.expires <= self.issued:
            raise ValueError("invalid_event")
        return self


class Schedule(Work):
    kind: Literal["schedule"]
    revision: int = Field(gt=0, lt=2**63)
    zone: str = Field(min_length=1, max_length=96)
    start: int = Field(ge=0, le=4102444800)
    interval: int = Field(ge=1, le=31536000)
    count: int = Field(ge=1, le=256)
    grace: int = Field(ge=0)
    ttl: int = Field(ge=1, le=31536000)
    missed: Literal["catch_up", "hold", "skip"]

    @model_validator(mode="after")
    def valid_calendar(self):
        if self.grace >= self.ttl or not self.prompt.strip() or "\x00" in self.prompt:
            raise ValueError("invalid_schedule")
        try:
            ZoneInfo(self.zone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("invalid_zone") from None
        return self


class History(Record):
    kind: Literal["history"]
    revision: int = Field(gt=0, lt=2**63)


class Resolve(Record):
    kind: Literal["release", "skip"]
    revision: int = Field(gt=0, lt=2**63)
    slot: int = Field(ge=0, lt=256)


class Retire(Record):
    kind: Literal["retire"]
    revision: int = Field(gt=0, lt=2**63)


class Query(Record):
    message: Name


class Receipt(Query):
    event_id: str = Field(pattern=r"^[a-f0-9-]{36}$")


class Envelope(Record):
    body: (
        Message
        | Frame
        | Caption
        | Listen
        | Playback
        | Event
        | Schedule
        | Retire
        | Resolve
        | History
        | Receipt
        | Query
    )
    signature: str = Field(pattern=r"^[a-f0-9]{128}$")


def signing_bytes(owner, actor, source, body):
    """Sign the typed request including its fixed destination and all attachment bytes."""
    data = ["polyagent.channel.v1", *owner, actor, source.model_dump(), body.model_dump()]
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("ascii")


def _verify(owner, actor, source, envelope):
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(source.public_key))
    try:
        key.verify(
            bytes.fromhex(envelope.signature), signing_bytes(owner, actor, source, envelope.body)
        )
    except InvalidSignature:
        raise StorageError("role_mismatch") from None


def _key(reply):
    return "channel-" + _digest(reply)


def _admit(store, owner, actor, source, body, message, *, db=None, labels=(), **context):
    reply = {"source": source.model_dump(), "message": message}
    attachments = {path: sha256(text.encode()).hexdigest() for path, text in body.files.items()}
    run = store.enqueue(
        owner,
        None,
        _key(reply),
        body.prompt,
        "agent",
        recipient=actor,
        initial_files=body.files or None,
        workspace=bool(body.files),
        channel={**reply, "attachments": attachments, **context},
        admission=db,
        scheduled_labels=labels,
    )
    return {"id": run, "message": message, "attachments": attachments}


def handle(store, caller, envelope):
    body = envelope.body
    owner, actor, source = caller.owner, caller.id, caller.channel
    _verify(owner, actor, source, envelope)
    if source.frames_only:
        # Receipt extends Query. Queries are scoped to this signed source.
        _require(isinstance(body, (Frame, Query)), "role_mismatch")
    if source.audio_only:
        _require(isinstance(body, (Listen, Caption, Playback, Query)), "role_mismatch")
    if isinstance(body, Listen):
        with store._transaction("api", owner) as db:
            version, rules = authorization.current(db)
            member = rules.subject(owner, actor)
            _require(
                member and member.channel == source and "audio" in member.capture, "policy_access"
            )
            labels = {member.initial, rules.frames["audio"], rules.frames["caption"]}
            _require(
                rules.eligible(member, labels)
                and all("listen" in rules.classes[c].delivery for c in labels),
                "policy_access",
            )
            return {"policy": version}
    if isinstance(body, Caption):
        _require(not source.service, "role_mismatch")
        reply = {"source": source.model_dump(), "message": body.message}
        rid = store.enqueue(
            owner,
            None,
            _key(reply),
            body.text,
            "agent",
            recipient=actor,
            channel={**reply, "speech": body.model_dump(exclude={"message", "text"})},
            limits=Limits(requests=1),
        )
        return {"id": rid, "message": body.message, "samples": body.samples}
    if isinstance(body, Playback):
        reply = {"source": source.model_dump(), "message": body.message}
        return store.channel_delivery(owner, actor, _key(reply), reply, None, playback=body)
    if isinstance(body, Query):
        reply = {"source": source.model_dump(), "message": body.message}
        return store.channel_delivery(
            owner, actor, _key(reply), reply, body.event_id if isinstance(body, Receipt) else None
        )
    if isinstance(body, Frame):
        _require(not source.service, "role_mismatch")
        reply = {"source": source.model_dump(), "message": body.message}
        frame = body.manifest()
        rid = store.enqueue(
            owner,
            None,
            _key(reply),
            body.prompt,
            "agent",
            recipient=actor,
            channel={**reply, "frame": frame},
            frame_data=body.pixels(),
            limits=Limits(requests=1),
        )
        return {"id": rid, "message": body.message, "sha256": frame["sha256"]}
    if isinstance(body, Message):
        _require(not source.service, "role_mismatch")
        return _admit(store, owner, actor, source, body, body.message)
    _require(source.service, "role_mismatch")
    if isinstance(body, Event):
        return _admit(
            store,
            owner,
            actor,
            source,
            body,
            body.message,
            event={"issued": body.issued, "expires": body.expires},
        )
    return _calendar(store, owner, actor, source, envelope)


def _now(db):
    return db.execute(
        "SELECT floor(extract(epoch FROM clock_timestamp()))::bigint AS now"
    ).fetchone()["now"]


def _withdrawn(db, row, scope, version):
    # The policy is an append-only ledger. A missing registration in even one
    # version ends the schedule. A later grant cannot revive suspended work.
    tenant, user, actor = scope
    count = db.execute(
        """SELECT count(*) AS n FROM model_policies p
           WHERE p.version > %s AND p.version <= %s AND EXISTS (
               SELECT FROM jsonb_array_elements(p.body->'subjects') AS s
               WHERE s->>'tenant'=%s AND s->>'user'=%s AND s->>'id'=%s AND s->'channel'=%s)""",
        (row["policy_version"], version, tenant, user, actor, Jsonb(row["source"])),
    ).fetchone()["n"]
    return count != version - row["policy_version"]


def _calendar(store, owner, actor, source, envelope=None):
    action = envelope.body if envelope else None
    with store._transaction("api", owner) as db:
        version, rules = authorization.current(db)
        subject = rules and rules.subject(owner, actor)
        _require(subject and subject.channel == source and source.service, "policy_access")
        scope = (*owner, actor)
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (_digest(scope),))
        query = "SELECT * FROM schedules WHERE tenant_id=%s AND user_id=%s AND actor=%s"
        latest = db.execute(query + " ORDER BY revision DESC LIMIT 1", scope).fetchone()
        current = latest["revision"] if latest else 0
        if isinstance(action, (Schedule, Retire)):
            if current == action.revision:
                _require(
                    latest["envelope"] == envelope.model_dump()
                    and latest["source"] == source.model_dump()
                    and (isinstance(action, Retire) or not _withdrawn(db, latest, scope, version)),
                    "conflict",
                )
            else:
                _require(action.revision == current + 1, "conflict")
                labels = {subject.initial, *rules.classify(action.model_dump())}
                if isinstance(action, Schedule) and action.files:
                    _require(store.workspace_image, "workspace_disabled")
                    _validate_upload(action.files, None)
                    labels.add(rules.workspace)
                _require(rules.eligible(subject, labels), "policy_access")
                db.execute(
                    """INSERT INTO schedules(tenant_id,user_id,actor,revision,envelope,source,labels,policy_version)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        *scope,
                        action.revision,
                        Jsonb(envelope.model_dump()),
                        Jsonb(source.model_dump()),
                        sorted(labels),
                        version,
                    ),
                )
            return {"revision": action.revision, "operation": _digest(envelope.model_dump())}
        if action is None and latest is None:
            return []
        row = latest
        if isinstance(action, History) and action.revision != current:
            row = db.execute(query + " AND revision=%s", (*scope, action.revision)).fetchone()
        _require(row and row["source"] == source.model_dump(), "not_found")
        saved = Envelope.model_validate(row["envelope"])
        _verify(owner, actor, source, saved)
        plan = saved.body
        if isinstance(plan, Retire):
            _require(not isinstance(action, Resolve), "conflict")
            return []
        _require(isinstance(plan, Schedule) and row["revision"] == plan.revision, "conflict")
        withdrawn = _withdrawn(db, row, scope, version)
        if withdrawn and not isinstance(action, History):
            _require(action is None, "conflict")
            return []
        labels = set(row["labels"]) | {subject.initial} | rules.classify(plan.model_dump())
        if plan.files:
            labels.add(rules.workspace)
        _require(rules.eligible(subject, labels), "policy_access")
        if isinstance(action, History):
            _require(all("channel" in rules.classes[c].delivery for c in labels), "policy_access")
        if isinstance(action, Resolve):
            _require(plan.revision == action.revision and action.slot < plan.count, "conflict")
        past = db.execute(
            """SELECT * FROM occurrences WHERE tenant_id=%s AND user_id=%s AND actor=%s AND revision=%s
            ORDER BY slot,held DESC""",
            (*scope, plan.revision),
        ).fetchall()
        seen = {r["slot"]: r for r in past}
        now = _now(db)
        processed = []
        for slot in range(plan.count):
            if isinstance(action, Resolve) and slot != action.slot:
                continue
            due = plan.start + slot * plan.interval
            key = "s." + _digest([source.service, plan.revision, slot, due])[:62]
            previous = seen.get(slot)
            before = previous and previous["decision"]
            local = datetime.fromtimestamp(due, ZoneInfo(plan.zone)).isoformat()
            info = {"slot": slot, "due": due, "local": local, "message": key}
            if isinstance(action, History):
                state = before or "pending"
                if state in ("pending", "held"):
                    if withdrawn:
                        state = "revoked"
                    elif current != plan.revision:
                        state = "superseded"
                processed.append(
                    {
                        **info,
                        "decision": state,
                        "held": any(r["held"] and r["slot"] == slot for r in past),
                    }
                )
                continue
            if isinstance(action, Resolve):
                wanted = "queued" if action.kind == "release" else "skipped"
                if before == wanted and any(r["held"] and r["slot"] == slot for r in past):
                    return [{**info, "decision": before}]
                _require(before == "held" and now >= due, "conflict")
            elif before not in (None, "held") or now < due:
                continue
            if now >= due + plan.ttl:
                decision = "expired"
            elif isinstance(action, Resolve):
                decision = wanted
            elif before == "held":
                continue
            elif now <= due + plan.grace or plan.missed == "catch_up":
                decision = "queued"
            else:
                decision = "held" if plan.missed == "hold" else "skipped"
            run = None
            if decision == "queued":
                details = {
                    **info,
                    "zone": plan.zone,
                    "revision": plan.revision,
                    "missed": plan.missed,
                    "policy": row["policy_version"],
                    "operation": _digest(row["envelope"]),
                }
                try:
                    with db.transaction():
                        run = _admit(
                            store,
                            owner,
                            actor,
                            source,
                            plan,
                            key,
                            db=db,
                            labels=tuple(labels),
                            schedule=details,
                        )["id"]
                except StorageError as exc:
                    if str(exc) not in ("queue_full", "tenant_budget") or isinstance(
                        action, Resolve
                    ):
                        raise
                    # Keep earlier slots and leave this occurrence pending.
                    processed.append(
                        {**info, "decision": "full" if str(exc) == "queue_full" else "budget"}
                    )
                    break
            db.execute(
                """INSERT INTO occurrences(tenant_id,user_id,actor,revision,slot,due,decision,run_id)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                (*scope, plan.revision, slot, due, decision, run),
            )
            processed.append({**info, "decision": decision})
            if len(processed) >= 16:
                break
        return processed


def tick(store):
    """A bounded stateless scheduler pass. Re-check registration under each admission lock."""
    with store._transaction("api") as db:
        _, rules = authorization.current(db)
    _require(rules, "policy_access")
    counts = {
        "budget": 0,
        "full": 0,
        "errors": 0,
        "held": 0,
        "skipped": 0,
        "queued": 0,
        "expired": 0,
    }
    for subject in rules.subjects:
        if not subject.channel or not subject.channel.service:
            continue
        try:
            for item in _calendar(
                store, (subject.tenant, subject.user), subject.id, subject.channel
            ):
                counts[item["decision"]] += 1
        except StorageError:
            counts["errors"] += 1
    return counts
