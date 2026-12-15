"""Owner-approved, read-only views of a successful server transfer."""

from typing import Literal

from psycopg.types.json import Jsonb
from pydantic import Field

from . import access
from . import workspace as ws
from .git_snapshot import _paths
from .storage import (
    StorageError,
    _completed,
    _digest,
    _event,
    _outstanding,
    _require,
    _snapshot,
    _workspace_chain,
)
from .workstation import Model


class Share(Model):
    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    viewer_user: str = Field(pattern=r"^[\w.-]{1,64}$")
    viewer: str = Field(pattern=r"^[\w.-]{1,64}$")
    classification: Literal["synthetic"]
    result: bool
    history: bool
    files: list[str] = Field(max_length=128)
    seconds: int = Field(ge=1, le=3600)
    approve: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


def summary(store, owner, run_id):
    with store._observe_run(owner, run_id) as (db, run):
        arrival = _event(db, run, "run.queued").get("arrival")
        _require(arrival, "not_found")
        return {
            "id": run_id,
            "session_id": run["session_id"],
            "status": run["status"],
            "operation": _digest(arrival),
            "through": arrival["through"],
            "path": f"/runs/{run_id}",
        }


def _materialize(store, owner, run_id, scope):
    with store._observe_run(owner, run_id) as (db, run):
        initial = _event(db, run, "run.queued")
        arrival = initial.get("arrival")
        _require(arrival and arrival["classification"] == "synthetic", "not_found")
        _require(
            run["status"] == "succeeded"
            and not _outstanding(db, run_id)
            and run["request_digest"] == _digest(initial),
            "conflict",
        )
        result = {"id": run_id, "session_id": run["session_id"]}
        if scope["result"]:
            answer = _event(db, run, "run.succeeded")["result"]
            _require(not ws.SECRET.search(answer), "sensitive_content")
            result["result"] = answer
        if scope["history"]:
            events = db.execute(
                """SELECT kind,seq FROM events WHERE run_id=%s
                AND kind IN ('run.queued','tool.completed','run.succeeded') ORDER BY seq""",
                (run_id,),
            ).fetchall()
            names = {seq: call["name"] for call, _, seq in _completed(db, run)}
            for event in events:
                if event["kind"] == "tool.completed":
                    _require(event["seq"] in names, "conflict")
                    event["tool"] = names[event["seq"]]
            result["history"] = {
                "source": arrival["history"],
                "server": events,
                "prompt": initial["prompt"],
            }
        if scope["files"]:
            version, digest, _ = _workspace_chain(db, run, initial, revisions=[])
            tree = _snapshot(db, run["session_id"], version)
            _require(
                digest == tree["digest"] and set(scope["files"]) <= tree["files"].keys(), "conflict"
            )
            result["version"] = version
            result["files"] = {f: tree["files"][f] for f in scope["files"]}
            try:
                _paths(scope["files"])
                ws.validate(result["files"])
            except ValueError:
                raise StorageError("invalid_selection") from None
        _require(
            access.permitted(db, content=result, workspace=bool(scope["files"])), "policy_access"
        )
        return result


def share(store, owner, run_id, by, request):
    _require(request.result or request.files or request.history)
    scope = request.model_dump(exclude={"approve"})
    view = _materialize(store, owner, run_id, scope)
    digest = _digest([list(owner), by, scope, view])
    if request.approve is None:
        return {"scope": scope, "view": view, "digest": digest}
    _require(request.approve == digest, "conflict")
    with store._transaction("approver", owner) as db:
        _require(
            access.permitted(db, content=view, workspace=bool(scope["files"])), "policy_access"
        )
        db.execute(
            """INSERT INTO result_shares
            (run_id,session_id,tenant_id,user_id,id,scope,digest,approved_by,expires_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,clock_timestamp()+%s*interval '1 second')
            ON CONFLICT (run_id,id) DO NOTHING""",
            (
                run_id,
                view["session_id"],
                *owner,
                request.id,
                Jsonb(scope),
                digest,
                by,
                request.seconds,
            ),
        )
        row = db.execute(
            """SELECT digest,expires_at,revoked_at FROM result_shares WHERE run_id=%s AND id=%s""",
            (run_id, request.id),
        ).fetchone()
        _require(row and row["digest"] == digest, "conflict")
        return {**row, "path": f"/runs/{run_id}/shares/{request.id}"}


def revoke(store, owner, run_id, grant_id, by):
    with store._transaction("approver", owner) as db:
        row = db.execute(
            """UPDATE result_shares SET revoked_at=coalesce(revoked_at,clock_timestamp()),
            revoked_by=coalesce(revoked_by,%s) WHERE run_id=%s AND id=%s RETURNING id""",
            (by, run_id, grant_id),
        ).fetchone()
        _require(row, "not_found")


def read(store, viewer, run_id, grant_id):
    owner = (viewer.tenant, viewer.review_owner)

    def active(content=None):
        with store._transaction("api", owner) as db:
            row = db.execute(
                """SELECT scope,digest,approved_by FROM result_shares
                WHERE run_id=%s AND id=%s AND revoked_at IS NULL AND expires_at>clock_timestamp()
                  AND scope->>'viewer_user'=%s AND scope->>'viewer'=%s""",
                (run_id, grant_id, viewer.user, viewer.id),
            ).fetchone()
            _require(row, "not_found")
            _require(
                access.permitted(db, content=content, workspace=bool(row["scope"]["files"])),
                "policy_access",
            )
            return row

    grant = active()
    scope = grant["scope"]
    result = _materialize(store, owner, run_id, scope)
    _require(
        grant["digest"] == _digest([list(owner), grant["approved_by"], scope, result]), "conflict"
    )
    _require(active(result) == grant, "not_found")
    return result
