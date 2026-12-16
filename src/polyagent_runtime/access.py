"""Use the authenticated HTTP identity in every owner-scoped storage transaction."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID

from . import authorization


@dataclass(frozen=True)
class Access:
    owner: tuple[str, str]
    actor: str
    route: str
    method: str
    params: dict
    channel: authorization.Channel | None


active: ContextVar[Access | None] = ContextVar("access", default=None)


@contextmanager
def bind(caller, request, route):
    token = active.set(
        Access(
            caller.owner,
            caller.id,
            route,
            request.method,
            request.path_params.copy(),
            caller.channel,
        )
    )
    try:
        yield
    finally:
        active.reset(token)


def audience(access):
    if access.method == "DELETE":
        return None
    route = access.route
    if "/shares" in route:
        return "share"
    if "/previews" in route:
        return "preview"
    if (
        route == "/artifacts"
        or route.startswith("/artifacts/")
        or route == "/sessions/{session_id}/artifacts"
    ):
        return "artifact"
    if "/submissions" in route:
        return "form"
    if route.endswith("/git-handoff"):
        return "git"
    return None


def resources(db, access):
    params = access.params
    if "session_id" in params:
        return [str(UUID(params["session_id"]))]
    if "run_id" in params:
        rid = str(UUID(params["run_id"]))
        if access.route.endswith(("/tasks", "/revisions", "/control")):
            return [
                row["session_id"]
                for row in db.execute(
                    "SELECT DISTINCT session_id FROM runs WHERE id=%s OR plan_id=%s", (rid, rid)
                )
            ]
        row = db.execute("SELECT session_id FROM runs WHERE id=%s", (rid,)).fetchone()
        return [row["session_id"]] if row else []
    for name, query in (
        ("approval_id", "SELECT session_id FROM approvals WHERE id=%s"),
        ("question_id", "SELECT session_id FROM approvals WHERE id=%s"),
        ("artifact_id", "SELECT session_id FROM artifacts WHERE id=%s"),
        ("identifier", "SELECT session_id FROM submissions WHERE id=%s"),
    ):
        if name in params:
            row = db.execute(query, (str(UUID(params[name])),)).fetchone()
            return [row["session_id"]] if row else []
    return []


def permitted(db, *, sessions=(), extra=(), content=None, workspace=False):
    access = active.get()
    if not access:
        return True
    _, rules = authorization.current(db)
    if not rules:
        return not access.channel
    actor = rules.subject(access.owner, access.actor)
    if not actor or actor.channel != access.channel:
        return False
    if (
        access.method == "POST"
        and (
            access.route.endswith(
                (
                    "/revisions",
                    "/control",
                    "/review",
                    "/shares",
                    "/grants",
                    "/previews",
                    "/terminal",
                    "/revise",
                    "/transfer",
                )
            )
            or access.route == "/artifacts/retire"
            or "/submissions" in access.route
        )
        and not actor.approve
    ):
        return False
    labels = {actor.initial, *extra}
    if workspace:
        labels.add(rules.workspace)
    if content is not None:
        labels.update(rules.classify(content))
    if "filename" in access.params:
        path = "/memories/" + access.params["filename"]
        labels.update(rules.document_labels(path))
    for session in {*sessions, *resources(db, access)}:
        if not db.execute("SELECT 1 FROM sessions WHERE id=%s", (session,)).fetchone():
            return False
        labels.update(authorization.provenance(db, rules, session)[0])
    if not rules.eligible(actor, labels):
        return False
    destination = audience(access)
    return not destination or all(destination in rules.classes[label].delivery for label in labels)
