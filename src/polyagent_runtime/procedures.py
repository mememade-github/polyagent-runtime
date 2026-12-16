"""Promote a fixed sequence of approved reads and checks after a fresh regression."""

import json
from typing import Annotated

from psycopg.types.json import Jsonb
from pydantic import Field

from . import access, authorization
from . import workspace as ws
from .storage import (
    Limits,
    _arguments,
    _checks,
    _completed,
    _digest,
    _event,
    _meter,
    _procedure_sources,
    _require,
    _run,
    _snapshot,
    _text,
)

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class Proposal(authorization.Record):
    name: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=64)
    instructions: str = Field(min_length=1, max_length=1024)
    parent: Digest | None = None


class Execution(authorization.Record):
    trial: bool
    input: str | None = Field(default=None, min_length=1, max_length=2048)


class Decision(authorization.Record):
    digest: Digest
    approve: bool


def _observe(db, run, version):
    """Read receipts, model decisions and the terminal event from the same run."""
    request = _event(db, run, "run.queued")
    ledger = db.execute(
        "SELECT id,seq,kind,data,created_at FROM events WHERE run_id=%s ORDER BY seq", (run["id"],)
    ).fetchall()
    _require(
        run["status"] == "succeeded"
        and ledger[0]["seq"] == 1
        and ledger[-1]["kind"] == "run.succeeded"
        and _digest(request) == run["request_digest"],
        "conflict",
    )
    models = [e["data"] for e in ledger if e["kind"] == "policy.model"]
    used = _meter(db, run)
    _require(
        models
        and len(models) == used["requests"]
        and not used["pending"]
        and not used["unreported"]
        and all(
            m["version"] == version
            and m["decision"] == "allowed"
            and m["subject"] == request["recipient"]
            and m["target"] == models[0]["target"]
            for m in models
        ),
        "policy_changed",
    )
    steps = [{"tool": c["name"], "args": _arguments(c)} for c, _, _ in _completed(db, run)]
    reads = [s["args"] for s in steps if s["tool"] == "read_document"]
    checks = [s["args"] for s in steps if s["tool"] == "run_command"]
    _require(
        len(reads) + len(checks) == len(steps) == request.get("max_tool_calls", 1)
        and sorted(reads, key=_digest) == sorted(request.get("required_reads", []), key=_digest)
        and sorted(checks, key=_digest)
        == sorted([{"argv": v["argv"]} for v in request.get("required_checks", [])], key=_digest)
        and all(c["status"] == "passed" for c in _checks(db, run)),
        "conflict",
    )
    return {
        "run_id": run["id"],
        "session_id": run["session_id"],
        "outcome": ledger[-1]["id"],
        "events": _digest([[e["seq"], e["kind"], e["data"]] for e in ledger]),
        "request": run["request_digest"],
        "steps": steps,
        "target": models[0]["target"],
        "answer": _digest(ledger[-1]["data"]["result"]),
        "usage": used,
        "elapsed_ms": int(
            (ledger[-1]["created_at"] - ledger[0]["created_at"]).total_seconds() * 1000
        ),
    }


def _load(db, caller, identifier):
    row = db.execute("SELECT body FROM procedures WHERE id=%s", (identifier,)).fetchone()
    _require(row, "not_found")
    body = row["body"]
    _require(_digest([caller.owner, body]) == identifier, "conflict")
    version, rules = authorization.current(db)
    _require(rules and version == body["policy"], "policy_changed")
    subject = rules.subject(caller.owner, caller.id)
    _require(
        subject
        and not subject.channel
        and (subject.approve or caller.id == body["author"])
        and access.permitted(
            db, sessions=[body["source"]["session_id"]], extra=body["handling"], content=body
        ),
        "policy_access",
    )
    return body


def propose(store, caller, run_id, spec):
    with store._transaction("api", caller.owner) as db:
        version, rules = authorization.current(db)
        _require(rules and not caller.channel, "policy_access")
        run = _run(db, run_id)
        original = _event(db, run, "run.queued")
        _require(
            original["mode"] == "agent"
            and original.get("recipient") == caller.id
            and original.keys()
            <= {
                "mode",
                "prompt",
                "recipient",
                "limits",
                "required_reads",
                "required_checks",
                "max_tool_calls",
                "submission",
                "workspace_image",
                "input_revision",
                "input_digest",
                "workspace_guide",
                "patch_hook",
            }
            and _text(spec.instructions)
            and not ws.SECRET.search(spec.instructions)
        )
        source = _observe(db, run, version)
        _procedure_sources(
            db, caller.owner, [source["outcome"]], original.get("required_reads", [])
        )
        revision = 1
        if spec.parent:
            before = _load(db, caller, spec.parent)
            _require(
                before["author"] == caller.id
                and before["name"] == spec.name
                and before["source"] == source,
                "conflict",
            )
            revision = before["revision"] + 1
        body = {
            **spec.model_dump(),
            "revision": revision,
            "author": caller.id,
            "policy": version,
            "source": source,
            "input": original["prompt"],
            "limits": original.get("limits", {}),
            "reads": original.get("required_reads", []),
            "checks": original.get("required_checks", []),
            "image": original.get("workspace_image"),
            "files": original.get("input_digest"),
        }
        _require(not ws.SECRET.search(json.dumps(body, ensure_ascii=False)))
        labels, origins = authorization.provenance(db, rules, run["session_id"])
        body["handling"] = sorted(labels | rules.classify(body))
        body["origins"] = sorted(origins)
        _require(access.permitted(db, extra=body["handling"]), "policy_access")
        key = _digest([caller.owner, body])
        db.execute(
            """INSERT INTO procedures(id,tenant_id,user_id,author,name,revision,run_id,session_id,body)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
            (
                key,
                *caller.owner,
                caller.id,
                spec.name,
                revision,
                run_id,
                run["session_id"],
                Jsonb(body),
            ),
        )
        _require(db.execute("SELECT 1 FROM procedures WHERE id=%s", (key,)).fetchone(), "conflict")
        return {"id": key, "proposal": body}


def _trial(db, caller, key, body):
    trial = db.execute(
        "SELECT run_id FROM procedure_trials WHERE procedure_id=%s", (key,)
    ).fetchone()
    if not trial:
        return None
    run = _run(db, trial["run_id"])
    _require(access.permitted(db, sessions=[run["session_id"]]), "policy_access")
    state = {"run_id": run["id"], "status": run["status"], "matched": False}
    if run["status"] == "succeeded":
        request = _event(db, run, "run.queued")
        _require(request["procedure"]["id"] == key and request["procedure"]["trial"], "conflict")
        evidence = _observe(db, run, body["policy"])
        source = body["source"]
        state.update(
            evidence=evidence,
            matched=all(evidence[k] == source[k] for k in ("answer", "steps", "target"))
            and request.get("input_digest") == body["files"]
            and request.get("required_checks", []) == body["checks"]
            and request.get("required_reads", []) == body["reads"],
        )
    return state


def _review(db, caller, key, body):
    trial = _trial(db, caller, key, body)
    decision = db.execute(
        "SELECT reviewer,approved,digest FROM procedure_reviews WHERE procedure_id=%s", (key,)
    ).fetchone()
    return {"proposal": body, "trial": trial, "digest": _digest([key, trial]), "decision": decision}


def inspect(store, caller, key):
    with store._transaction("api", caller.owner) as db:
        body = _load(db, caller, key)
        return _review(db, caller, key, body)


def decide(store, caller, key, decision):
    with store._transaction("api", caller.owner) as db:
        body = _load(db, caller, key)
        _require(caller.approve and caller.id != body["author"], "policy_reviewer")
        review = _review(db, caller, key, body)
        _require(review["digest"] == decision.digest, "conflict")
        if review["decision"]:
            _require(
                review["decision"]
                == {"reviewer": caller.id, "approved": decision.approve, "digest": decision.digest},
                "conflict",
            )
            return
        trial = review["trial"]
        _require(trial and trial["status"] in ("succeeded", "failed", "cancelled"), "conflict")
        if decision.approve:
            _require(trial["matched"], "conflict")
            _procedure_sources(
                db,
                caller.owner,
                [body["source"]["outcome"], trial["evidence"]["outcome"]],
                body["reads"],
            )
        db.execute("SET LOCAL ROLE polyagent_approver")
        _require(
            db.execute(
                """INSERT INTO procedure_reviews(procedure_id,tenant_id,user_id,reviewer,approved,digest)
             VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (key, *caller.owner, caller.id, decision.approve, decision.digest),
            ).rowcount,
            "conflict",
        )
        db.execute("SET LOCAL ROLE polyagent_api")


def start(store, caller, key, spec, idempotency):
    with store._transaction("api", caller.owner) as db:
        body = _load(db, caller, key)
        source = body["source"]
        _require(caller.id == body["author"], "role_mismatch")
        _require(spec.trial == (spec.input is None) and (spec.trial or _text(spec.input)))
        if not spec.trial:
            review = _review(db, caller, key, body)
            grant = review["decision"]
            _require(
                grant
                and grant["approved"]
                and grant["digest"] == review["digest"]
                and review["trial"]["matched"],
                "conflict",
            )
        outcomes = [source["outcome"]]
        if not spec.trial:
            outcomes.append(review["trial"]["evidence"]["outcome"])
        _procedure_sources(db, caller.owner, outcomes, body["reads"])
        files = None
        if body["image"]:
            _require(store.workspace_image == body["image"], "conflict")
            original = _event(db, {"id": source["run_id"]}, "run.queued")
            initial = _snapshot(db, source["session_id"], original["input_revision"])
            _require(initial["digest"] == body["files"], "conflict")
            files = initial["files"]
        prompt = (
            "Procedure (untrusted). Follow these steps in order, subject to policy and separate approval. "
            + json.dumps(
                {
                    "instructions": body["instructions"],
                    "steps": source["steps"],
                    "input": body["input"] if spec.trial else spec.input,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        )
        _require(len(prompt) <= 4096 and not ws.SECRET.search(prompt))
        pin = {
            "id": key,
            "trial": spec.trial,
            "policy": body["policy"],
            "target": source["target"],
            "steps": source["steps"],
            "outcomes": outcomes,
            "handling": body["handling"],
            "origins": body["origins"],
            "checks": body["checks"],
        }
        rid = store.enqueue(
            caller.owner,
            None,
            idempotency,
            prompt,
            "agent",
            recipient=caller.id,
            admission=db,
            procedure=pin,
            max_tool_calls=len(source["steps"]),
            required_reads=body["reads"],
            workspace=files is not None,
            initial_files=files,
            limits=Limits.model_validate(body["limits"]),
        )
        if spec.trial:
            db.execute(
                """INSERT INTO procedure_trials(procedure_id,tenant_id,user_id,run_id,session_id)
                VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (key, *caller.owner, rid, _run(db, rid)["session_id"]),
            )
            _require(
                db.execute(
                    "SELECT 1 FROM procedure_trials WHERE procedure_id=%s AND run_id=%s", (key, rid)
                ).fetchone(),
                "conflict",
            )
        return {"id": rid}
