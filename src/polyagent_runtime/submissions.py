"""Approve a prepared form once. Reconcile a lost reply without repeating the change."""

import json
import re
from hashlib import sha256
from typing import Annotated, Literal
from uuid import uuid4

import httpx
from psycopg.types.json import Jsonb
from pydantic import Field

from . import access, uploads
from . import workspace as ws
from .storage import _completed, _digest, _require, _run, _snapshot

Label = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
Identity = Annotated[str, Field(pattern=r"^[\w.-]{1,64}$")]


class Receiver(ws.Arguments):
    """An operator-managed, owner-specific broker contract. Never read from a run."""

    tenant: Identity
    user: Identity
    approver: Identity
    recipient: Label
    operation: Label
    compensate: Label | None = None
    fields: list[Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")]] = Field(
        min_length=1, max_length=6
    )
    revision: Label
    socket: str = Field(pattern=r"^/[a-zA-Z0-9_.\-/]+$", max_length=100)
    contract: Literal["atomic-receipt-v1", "atomic-upload-v1"]

    def capability(self):
        return self.model_dump(exclude={"socket", "tenant", "user", "approver"})

    def profile(self):
        return {**self.capability(), "binding": _digest(self.model_dump(exclude={"approver"}))}


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError()
    return result


def _request(receiver, method, path, **kwargs):
    # A new connection for each operation. No ambient proxy, redirect or cookie state.
    transport = httpx.HTTPTransport(uds=receiver.socket, trust_env=False, retries=0)
    with (
        httpx.Client(transport=transport, trust_env=False, timeout=3) as client,
        client.stream(method, "http://broker.invalid" + path, **kwargs) as response,
    ):
        if response.status_code != 200 or "content-encoding" in response.headers:
            return None
        raw = bytearray()
        for part in response.iter_raw(4096):
            if len(raw) + len(part) > 4096:
                return None
            raw.extend(part)
        return json.loads(raw.decode(), object_pairs_hook=_object)


def _exchange(receiver, row, *, send, upload=None):
    intent = row["intent"]
    operation = intent["id"]
    path = "/operations/" + operation
    headers = {
        "X-Intent": row["digest"],
        "X-Receiver": intent["recipient"],
        "X-Operation": intent["operation"],
        "X-Revision": receiver.revision,
    }
    if intent["original"]:
        headers["X-Original"] = intent["original"]
    attempted = not send
    try:
        if send:
            if _request(receiver, "GET", "/capabilities") != receiver.capability():
                return False
            if receiver.contract == "atomic-upload-v1" and not intent["original"]:
                if upload is None:
                    return False
                body = upload
                headers["Content-Type"] = "multipart/form-data; boundary=" + intent["boundary"]
            else:
                body = ws.form_body(intent["fields"])
                headers["Content-Type"] = "application/x-www-form-urlencoded"
            if sha256(body).hexdigest() != intent["body_sha256"]:
                return False
            attempted = True
            data = _request(receiver, "POST", path, headers=headers, content=body)
        else:
            data = _request(receiver, "GET", path, headers=headers)
        expected = {
            k: intent[k] for k in ("id", "recipient", "operation", "body_sha256", "original")
        }
        if receiver.contract == "atomic-upload-v1" and not intent["original"]:
            expected.update({k: intent[k] for k in ("filename", "file_sha256", "file_bytes")})
            if not isinstance(data, dict) or type(data.get("file_bytes")) is not int:
                return None
        if (
            isinstance(data, dict)
            and isinstance(data.get("receipt"), str)
            and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", data["receipt"])
            and data.get("status") in ("applied", "declined")
            and data
            == {
                **expected,
                "digest": row["digest"],
                "status": data["status"],
                "receipt": data["receipt"],
            }
        ):
            return data
    except (ValueError, httpx.HTTPError, OSError, RecursionError):
        if not attempted:
            return False
    # Even a missing ID may be a delayed commit. Only a conclusive receipt can settle it.
    return None


def _source(db, run):
    """Only the final approved action of a successful, unmodified workspace run."""
    _require(run["status"] == "succeeded", "conflict")
    steps = _completed(db, run)
    if steps and steps[-1][0]["name"] == "workspace_upload":
        call, result, _ = steps[-1]
        args = call["args"]
        command = result["result"]["command"]
        nav = call["browser"]
        _require(
            command.get("status") == "observed"
            and nav["upload"] == args
            and nav["classification"] == "synthetic"
            and command["input_sha256"] == call["input_sha256"]
            and command["image"] == call["image"],
            "conflict",
        )
        file = command["observation"]["upload"]
        _require(
            file["sha256"] == nav["sources"][args["name"]] and file["bytes"] == nav["file_bytes"],
            "conflict",
        )
        return {
            "call": call["id"],
            "approval": result["digest"],
            "image": call["image"],
            "version": call["version"],
            "workspace": call["workspace_sha256"],
            "file": args["page"],
            "document": nav["sources"][args["page"]],
            "target": args["target"],
            "filename": args["name"],
            "file_sha256": file["sha256"],
            "file_bytes": file["bytes"],
            "boundary": file["boundary"],
            "body_sha256": file["multipart_sha256"],
            "fields": [{"name": "file"}],
            "classification": nav["classification"],
            "recipient": args["recipient"],
            "operation": args["operation"],
        }
    _require(len(steps) >= 2, "conflict")
    previous, before, _ = steps[-2]
    call, result, _ = steps[-1]
    _require(
        previous["name"] == "workspace_browser"
        and call["name"] == "workspace_interact"
        and call["args"]["verb"] == "prepare",
        "conflict",
    )
    job = ws.interaction(previous, before["result"]["command"], call["args"])
    command = result["result"]["command"]
    action = job["action"]
    _require(
        call["browser"] == job
        and command.get("status") == "observed"
        and command.get("observation", {}).get("effect") == "prepared"
        and command["observation"]["post_sha256"] == action["body_sha256"]
        and command["input_sha256"] == call["input_sha256"]
        and command["image"] == call["image"],
        "conflict",
    )
    return {
        "call": call["id"],
        "approval": result["digest"],
        "image": call["image"],
        "version": call["version"],
        "workspace": call["workspace_sha256"],
        "file": job["files"][0],
        "document": action["document"],
        "screen": action["screen"],
        "target": action["target"],
        "fields": action["fields"],
        "body_sha256": action["body_sha256"],
        "recipient": action["value"],
        "operation": action["expected"],
    }


def _locked(db, identifier):
    # The update policy hides settled rows from FOR UPDATE. Serialize by key
    # before reading either an open row or its immutable terminal receipt.
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,1))", (identifier,))
    row = db.execute("SELECT * FROM submissions WHERE id=%s", (identifier,)).fetchone()
    _require(row, "not_found")
    _require(
        row["digest"] == _digest(row["intent"]) and row["id"] == row["intent"]["id"], "conflict"
    )
    return row


class Submissions:
    def __init__(self, store, receivers, principals):
        self.store = store
        self.routes = {}
        for receiver in receivers:
            owner = (receiver.tenant, receiver.user)
            if (
                owner in self.routes
                or receiver.compensate == receiver.operation
                or (receiver.contract == "atomic-upload-v1" and receiver.fields != ["file"])
                or len(receiver.fields) != len(set(receiver.fields))
                or any(p in ("", ".", "..") for p in receiver.socket.split("/")[1:])
                or not any(
                    p.owner == owner and p.approve and p.id == receiver.approver for p in principals
                )
                or not store.browser
            ):
                raise ValueError("Invalid receiver")
            self.routes[owner] = receiver

    def _route(self, caller):
        route = self.routes.get(caller.owner)
        _require(route and caller.approve and route.approver == caller.id, "role_mismatch")
        return route

    def list(self, caller, run_id):
        _require(caller.approve, "role_mismatch")
        with self.store._transaction("approver", caller.owner) as db:
            rows = db.execute(
                "SELECT * FROM submissions WHERE run_id=%s ORDER BY original NULLS FIRST, expires_at, id",
                (run_id,),
            ).fetchall()
            _require(access.permitted(db, content=rows), "policy_access")
            return rows

    def propose(self, caller, run_id, original=None):
        route = self._route(caller)
        # The run is terminal and its events are immutable. Keep tool receipts
        # outside the restricted approval role, as for normal history reads.
        with self.store._transaction("api", caller.owner) as db:
            run = _run(db, run_id)
            source = _source(db, run)
        with self.store._transaction("approver", caller.owner) as db:
            _require(
                (("filename" in source) == (route.contract == "atomic-upload-v1"))
                and source["recipient"] == route.recipient
                and source["operation"] == route.operation
                and [f["name"] for f in source["fields"]] == route.fields,
                "recipient_mismatch",
            )
            if original:
                parent = _locked(db, original)
                _require(
                    route.compensate
                    and parent["run_id"] == run_id
                    and not parent["original"]
                    and parent["status"] == "applied"
                    and parent["intent"]["profile"] == route.profile(),
                    "conflict",
                )
                # Retain the expired offer. A new ID is safe only if the previous
                # compensation never reached dispatch.
                db.execute(
                    """UPDATE submissions SET status='expired'
                              WHERE original=%s AND status='pending' AND expires_at<=clock_timestamp()""",
                    (original,),
                )
                source.update(
                    operation=route.compensate, fields=[], body_sha256=sha256(b"").hexdigest()
                )
            operation = str(uuid4())
            intent = {
                **source,
                "id": operation,
                "run": run_id,
                "session": run["session_id"],
                "tenant": caller.tenant,
                "user": caller.user,
                "approver": caller.id,
                "original": original,
                "profile": route.profile(),
            }
            _require(access.permitted(db, content=intent), "policy_access")
            row = db.execute(
                """INSERT INTO submissions
                (id,run_id,session_id,tenant_id,user_id,recipient,original,intent,digest)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING *""",
                (
                    operation,
                    run_id,
                    run["session_id"],
                    *caller.owner,
                    route.recipient,
                    original,
                    Jsonb(intent),
                    _digest(intent),
                ),
            ).fetchone()
            _require(row, "conflict")
            return row

    def decide(self, caller, identifier, digest, approve):
        route = self._route(caller)
        upload = None
        with self.store._transaction("approver", caller.owner) as db:
            row = _locked(db, identifier)
            intent = row["intent"]
            _require(row["status"] == "pending" and row["digest"] == digest, "conflict")
            _require(route.profile() == intent["profile"], "recipient_mismatch")
            _require(access.permitted(db, content=intent), "policy_access")
            if approve:
                _require(caller.id == intent["approver"], "role_mismatch")
                if not row["original"]:
                    db.execute(
                        "SELECT id FROM sessions WHERE id=%s FOR UPDATE", (row["session_id"],)
                    )
                    head = _snapshot(db, row["session_id"], body=False)
                    _require(
                        head["version"] == intent["version"]
                        and head["digest"] == intent["workspace"]
                        and intent["image"] == self.store.workspace_image,
                        "conflict",
                    )
                # A second draft cannot bypass an unresolved dispatch, even in another session.
                db.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (_digest(caller.owner),))
                pending = db.execute(
                    "SELECT id FROM submissions WHERE recipient=%s AND status='unknown'",
                    (route.recipient,),
                ).fetchone()
                _require(not pending, "conflict")
                if not row["original"] and route.contract == "atomic-upload-v1":
                    duplicate = db.execute(
                        """SELECT id FROM submissions s WHERE recipient=%s AND original IS NULL
                        AND status='applied' AND intent->>'operation'=%s AND intent->>'file_sha256'=%s
                        AND NOT EXISTS (SELECT FROM submissions c WHERE c.original=s.id AND c.status='applied')""",
                        (route.recipient, intent["operation"], intent["file_sha256"]),
                    ).fetchone()
                    _require(not duplicate, "conflict")
                    # The session is locked. The approval role cannot read file contents.
                    db.execute("SET LOCAL ROLE polyagent_api")
                    tree = _snapshot(db, row["session_id"])
                    raw = tree["files"][intent["filename"]].encode()
                    _require(
                        tree["digest"] == intent["workspace"]
                        and len(raw) == intent["file_bytes"]
                        and sha256(raw).hexdigest() == intent["file_sha256"],
                        "conflict",
                    )
                    _require(
                        access.permitted(db, content=raw.decode(), workspace=True), "policy_access"
                    )
                    upload = uploads.multipart(intent["filename"], raw, intent["boundary"])
                    _require(sha256(upload).hexdigest() == intent["body_sha256"], "conflict")
                    db.execute("SET LOCAL ROLE polyagent_approver")
            row = db.execute(
                """UPDATE submissions SET status=%s, decided_by=%s, decided_at=clock_timestamp()
                WHERE id=%s AND status='pending' AND (NOT %s OR expires_at>clock_timestamp()) RETURNING *""",
                ("unknown" if approve else "cancelled", caller.id, identifier, approve),
            ).fetchone()
            _require(row, "expired")
        if not approve:
            return row
        # The commitment above is durable before the first byte leaves. No automatic replay.
        return self._finish(caller, route, row, send=True, upload=upload)

    def reconcile(self, caller, identifier):
        route = self._route(caller)
        with self.store._transaction("approver", caller.owner) as db:
            row = _locked(db, identifier)
            _require(route.profile() == row["intent"]["profile"], "recipient_mismatch")
            _require(row["status"] in ("unknown", "applied", "declined"), "conflict")
            _require(access.permitted(db, content=row), "policy_access")
        if row["status"] != "unknown":
            return row
        return self._finish(caller, route, row, send=False)

    def _finish(self, caller, route, row, *, send, upload=None):
        # The earlier commitment survives a disconnect. Reauthorize at the
        # exchange boundary and serialize the bounded send with policy changes.
        with self.store._transaction("approver", caller.owner) as db:
            _require(
                access.permitted(
                    db,
                    content=[row["intent"], upload.decode() if upload else ""],
                    workspace=bool(upload),
                ),
                "policy_access",
            )
            receipt = _exchange(route, row, send=send, upload=upload)
            current = _locked(db, row["id"])
            if receipt is None:
                return current
            if current["status"] != "unknown":
                _require(current["receipt"] == receipt, "conflict")
                return current
            return db.execute(
                """UPDATE submissions SET status=%s, receipt=%s, settled_at=clock_timestamp()
                   WHERE id=%s RETURNING *""",
                (
                    receipt["status"] if receipt else "not_sent",
                    Jsonb(receipt) if receipt else None,
                    row["id"],
                ),
            ).fetchone()
