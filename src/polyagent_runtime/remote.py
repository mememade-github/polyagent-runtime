"""Remote work remains separate from local sessions, tools and execution grants."""

from typing import Annotated, Literal

from psycopg.types.json import Jsonb
from pydantic import Field

from . import a2a_client as wire
from . import authorization as auth
from . import workspace as ws
from .storage import StorageError, _digest, _event, _require, _text

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Proposal(auth.Record):
    peer: auth.Name
    text: str = Field(min_length=1, max_length=4096)


class Decision(auth.Record):
    digest: Digest
    approve: bool


class Action(auth.Record):
    digest: Digest
    action: Literal["send", "subscribe", "get", "cancel", "answer"]
    text: str | None = Field(default=None, min_length=1, max_length=4096)


def _valid(text):
    _require(_text(text) and not ws.SECRET.search(text))


def _access(db, caller, body, content=None):
    version, rules = auth.current(db)
    _require(rules and version == body["policy"], "policy_changed")
    peer = rules.peers[body["peer"]]
    _require((peer.tenant, peer.user) == caller.owner, "policy_access")
    actor = rules.subject(caller.owner, peer.actor)
    labels, origins = auth.provenance(db, rules, body["session"])
    _require(not (auth.unavailable(db, rules) & origins), "memory_changed")
    labels.update([peer.result, actor.initial])
    labels.update(rules.classify([body["text"], content]))
    if content:
        # The recipient can concatenate separate messages in this context.
        labels.update(content["handling"])
        combined = "".join(content["inputs"]) + (content["pending"] or "")
        _valid(combined)
        labels.update(rules.classify(combined))
    _require(
        rules.eligible(actor, labels)
        and all(body["peer"] in rules.classes[c].peers for c in labels),
        "policy_access",
    )
    if caller.id != peer.actor:
        reviewer = rules.subject(caller.owner, caller.id)
        _require(
            caller.approve and reviewer and reviewer.approve and rules.eligible(reviewer, labels),
            "policy_reviewer",
        )
    return peer, labels


def propose(store, caller, rid, spec, listeners):
    _valid(spec.text)
    with store._transaction("api", caller.owner) as db:
        version, rules = auth.current(db)
        _require(
            rules
            and spec.peer in rules.peers
            and rules.peers[spec.peer].actor == caller.id
            and rules.peers[spec.peer].notifier in listeners,
            "policy_access",
        )
        run = db.execute(
            "SELECT id,session_id,status,mode FROM runs WHERE id=%s", (rid,)
        ).fetchone()
        _require(run and run["mode"] == "agent" and run["status"] == "succeeded", "conflict")
        _require(_event(db, run, "run.queued").get("recipient") == caller.id, "policy_access")
        body = {**spec.model_dump(), "policy": version, "run": rid, "session": run["session_id"]}
        _access(db, caller, body)
        key = _digest([caller.owner, body])
        db.execute(
            """INSERT INTO remote_tasks(id,tenant_id,user_id,run_id,session_id,proposal)
            VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (key, *caller.owner, rid, run["session_id"], Jsonb(body)),
        )
        return {"id": key}


def _load(db, caller, key):
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", ("remote/" + key,))
    record = db.execute(
        """SELECT proposal, created_at + interval '24 hours'>clock_timestamp() AS active
                  FROM remote_tasks WHERE id=%s""",
        (key,),
    ).fetchone()
    _require(record, "not_found")
    body = record["proposal"]
    _require(_digest([caller.owner, body]) == key, "conflict")
    row = db.execute(
        "SELECT seq,data FROM remote_steps WHERE task=%s ORDER BY seq DESC LIMIT 1", (key,)
    ).fetchone()
    state = (
        row["data"]
        if row
        else {
            "pending": body["text"],
            "inputs": [],
            "handling": [],
            "observation": None,
            "sent": 0,
            "unknown": None,
            "cancelled": False,
        }
    )
    seq = row["seq"] if row else 0
    peer, _ = _access(db, caller, body, state)
    digest = _digest([key, seq, state])
    review = db.execute(
        """SELECT reviewer,approved,created_at+interval '10 minutes'>clock_timestamp() AS active
                         FROM remote_reviews WHERE task=%s AND digest=%s""",
        (key, digest),
    ).fetchone()
    return {
        "id": key,
        "source": body,
        "seq": seq,
        "state": state,
        "digest": digest,
        "active": record["active"],
        "review": review,
    }, peer


def _step(db, caller, view, kind, state, binding=None):
    _require(view["seq"] < 128, "time_limit")
    _, labels = _access(db, caller, view["source"], state)
    state["handling"] = sorted(labels)
    row = db.execute(
        """INSERT INTO remote_steps(task,tenant_id,user_id,seq,kind,data,binding)
        VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING seq""",
        (view["id"], *caller.owner, view["seq"] + 1, kind, Jsonb(state), binding),
    ).fetchone()
    _require(row, "conflict")


def inspect(store, caller, key):
    with store._transaction("api", caller.owner) as db:
        view, peer = _load(db, caller, key)
        view["destination"] = peer.model_dump()
        view["notice"] = bool(
            db.execute(
                "SELECT 1 FROM remote_notices WHERE task=%s AND seq=%s", (key, view["seq"])
            ).fetchone()
        )
        view["history"] = db.execute(
            "SELECT seq,kind,created_at FROM remote_steps WHERE task=%s ORDER BY seq", (key,)
        ).fetchall()
        view["decisions"] = db.execute(
            """SELECT reviewer,approved,digest,created_at FROM remote_reviews WHERE task=%s ORDER BY created_at""",
            (key,),
        ).fetchall()
        return view


def decide(store, caller, key, request):
    with store._transaction("api", caller.owner) as db:
        view, peer = _load(db, caller, key)
        _require(caller.id != peer.actor and caller.approve, "policy_reviewer")
        _require(
            view["active"] and view["digest"] == request.digest and view["state"]["pending"],
            "conflict",
        )
        if prior := view["review"]:
            _require(
                prior["reviewer"] == caller.id and prior["approved"] == request.approve, "conflict"
            )
            return
        db.execute("SET LOCAL ROLE polyagent_approver")
        db.execute(
            """INSERT INTO remote_reviews(task,tenant_id,user_id,digest,reviewer,approved)
            VALUES (%s,%s,%s,%s,%s,%s)""",
            (key, *caller.owner, request.digest, caller.id, request.approve),
        )


def notify(store, caller, key, event):
    # A notice only prompts a read. It never modifies the content or grant.
    with store._transaction("api", caller.owner) as db:
        version, rules = auth.current(db)
        item = db.execute("""SELECT proposal FROM remote_tasks WHERE id=%s""", (key,)).fetchone()
        _require(item and rules and item["proposal"]["policy"] == version, "not_found")
        peer = rules.peers[item["proposal"]["peer"]]
        _require(peer.notifier == caller.id and caller.notice_only, "role_mismatch")
        last = db.execute(
            "SELECT seq,data FROM remote_steps WHERE task=%s ORDER BY seq DESC LIMIT 1", (key,)
        ).fetchone()
        result = last and last["data"]["observation"]
        _require(
            result
            and result["status"] in wire.ACTIVE
            and not last["data"]["cancelled"]
            and not last["data"]["unknown"],
            "conflict",
        )
        try:
            wire.checked(lambda: wire.notice(event, result))
        except wire.Invalid:
            raise StorageError("remote_unverified") from None
        db.execute(
            """INSERT INTO remote_notices(task,tenant_id,user_id,seq)
                   VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (key, *caller.owner, last["seq"]),
        )


def perform(store, caller, key, request, listeners):
    action = request.action
    with store._transaction("api", caller.owner) as db:
        view, peer = _load(db, caller, key)
        _require(caller.id == peer.actor, "role_mismatch")
        if action == "send":
            _require(peer.notifier in listeners, "policy_access")
        _require(view["digest"] == request.digest and view["active"], "conflict")
        state = view["state"]
        old = state["observation"]
        _require(
            not state["cancelled"] and (not old or old["status"] not in wire.FINAL), "conflict"
        )
        _require(not state["unknown"] or action == "get", "unresolved_effect")
        _require(view["seq"] < 128, "time_limit")
        if action == "answer":
            _require(old and old["status"] == "INPUT_REQUIRED" and not state["pending"], "conflict")
            _require(state["sent"] < 8 and view["seq"] < 125, "time_limit")
            _valid(request.text)
            _step(db, caller, view, "answer", {**state, "pending": request.text})
            return {"status": "pending"}
        _require(request.text is None)
        if action == "send":
            _require(state["pending"] and state["sent"] < 8 and view["seq"] < 126, "conflict")
            review = view["review"]
            _require(review and review["approved"] and review["active"], "policy_reviewer")
        elif action == "cancel":
            _require(old and view["seq"] < 126, "conflict")
        else:
            _require(
                old and not state["pending"] and (action == "get" or old["status"] in wire.ACTIVE),
                "conflict",
            )
        intent = {"text": state["pending"], "id": view["digest"]} if action == "send" else None
    client = wire.Client(view["source"]["peer"], peer)
    try:
        wire.checked(client.verify)
    except wire.Invalid:
        raise StorageError("remote_unverified") from None
    with store._transaction("api", caller.owner) as db:
        current, _ = _load(db, caller, key)
        _require(current == view, "conflict")
        if action in ("send", "cancel"):
            state = {
                **state,
                "inputs": state["inputs"] + ([state["pending"]] if action == "send" else []),
                "pending": None,
                "unknown": action,
                "sent": state["sent"] + int(action == "send"),
            }
            _step(db, caller, view, action + ".started", state)
            view, _ = _load(db, caller, key)
    # A reserved send is never retried. Unknown initial task IDs need external
    # reconciliation. Reads can resume only against an existing task binding.
    try:
        result = wire.checked(lambda: client.call(action, key, old, intent))
    except wire.Invalid:
        raise StorageError(
            "unresolved_effect" if action in ("send", "cancel") else "remote_unverified"
        ) from None
    with store._transaction("api", caller.owner) as db:
        current, _ = _load(db, caller, key)
        _require(current["digest"] == view["digest"] and current["active"], "conflict")
        if state["unknown"] == "cancel":
            _require(result["status"] == "CANCELED", "unresolved_effect")
        if action == "get" and state["unknown"] == "send":
            _require(result["status"] != "INPUT_REQUIRED", "unresolved_effect")
        binding = None if old else _digest([peer.endpoint, result["task"]])
        changed = {
            **state,
            "unknown": None,
            "observation": result,
            "cancelled": result["status"] == "CANCELED",
        }
        _step(db, caller, view, action + ".received", changed, binding)
        return {"status": result["status"]}
