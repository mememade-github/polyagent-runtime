"""Loopback API. Bind each bearer credential to an owner at startup."""

import asyncio
import json
import re
from contextlib import asynccontextmanager
from hmac import compare_digest
from threading import Event, Thread
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from psycopg import Error as DatabaseError
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from starlette.requests import ClientDisconnect

from . import access, channels, mcp_client, memory, procedures, remote, sharing
from .artifacts import Grant, Retirement
from .authorization import Channel
from .continuity import Continuity
from .gateway import Gateway, GatewayError
from .git_snapshot import GitSource
from .mcp_client import Roots
from .planning import Assignment, PlanControl, PlanRevision
from .relocation import Offer, Pair, Signed
from .runner import Worker
from .storage import (
    MAX_TOOL_CALLS,
    MODES,
    ExactResult,
    Limits,
    MemoryPage,
    Read,
    StorageError,
    Store,
    _digest,
)
from .submissions import Receiver, Submissions
from .workspace import Control, Preview, ReadOutput, Repair, RequiredCheck, RequiredStep
from .workstation import Selection


def unique_fields(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("Duplicate field")
    return values


class FramedRoute(APIRoute):
    """Reject ambiguous decisions before the framework chooses a value."""

    async def dispatch(self, request, handle):
        return await handle(request)

    def get_route_handler(self):
        handle = super().get_route_handler()

        async def checked(request: Request):
            if (
                getattr(request.app.state, "workstation", None)
                and request.method != "GET"
                and self.path
                not in {
                    "/workstation/runs",
                    "/runs/{run_id}/transfer",
                    "/runs/{run_id}/transfer/receipt",
                    "/approvals/{approval_id}/decision",
                    "/runs/{run_id}/cancel",
                    "/runs/{run_id}/receipt",
                }
            ):
                raise HTTPException(403, "workstation_only")
            for name in ("content-type", "idempotency-key", "last-event-id", "content-length"):
                if len(request.headers.getlist(name)) > 1:
                    raise HTTPException(422, "duplicate_header")
            if request.method in {"POST", "PUT"}:
                length = request.headers.get("content-length", "0")
                if "transfer-encoding" in request.headers or not length.isdecimal():
                    raise HTTPException(400, "invalid_framing")
                if len(length) > 6 or int(length) > 100_000:
                    raise HTTPException(413, "request_too_large")
                try:
                    data = await request.body()
                except ClientDisconnect:
                    raise HTTPException(400, "incomplete_request") from None
                if len(data) != int(length):
                    raise HTTPException(400, "incomplete_request")
                if data:
                    try:
                        # Check the original JSON token before FastAPI converts MCP arguments.
                        number = (
                            mcp_client._number
                            if self.path in ("/runs", "/sessions/{session_id}/runs")
                            else float
                        )
                        value = json.loads(
                            data.decode(), object_pairs_hook=unique_fields, parse_float=number
                        )
                        json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
                    except (ValueError, RecursionError):
                        raise HTTPException(422, "invalid_request") from None
            response = await self.dispatch(request, handle)
            response.headers["Cache-Control"] = "no-store"
            return response

        return checked


class RequestRoute(FramedRoute):
    """Bind an owner for the runtime API. Release sites authenticate their own caller."""

    async def dispatch(self, request, handle):
        if self.path.startswith("/health/"):
            return await handle(request)
        caller = request.app.state.identify(request)
        if caller.notice_only or self.path == "/remote/{key}/notice":
            if not caller.notice_only or self.path != "/remote/{key}/notice":
                raise HTTPException(403, "role_mismatch")
            return await handle(request)
        if (caller.channel is not None) != (self.path == "/channel"):
            raise HTTPException(403, "role_mismatch")
        with access.bind(caller, request, self.path):
            return await handle(request)


class Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Principal(Input):
    token: SecretStr = Field(min_length=32, max_length=256)
    tenant: str = Field(pattern=r"^[\w.-]{1,64}$")
    user: str = Field(pattern=r"^[\w.-]{1,64}$")
    approve: bool = False
    revise: bool = False
    channel: Channel | None = None
    notice_only: bool = False
    preview_only: bool = False
    artifact_only: bool = False
    review_owner: str | None = Field(default=None, pattern=r"^[\w.-]{1,64}$")
    # A configured name for the credential, recorded with decisions. Never the token.
    id: str = Field(pattern=r"^[\w.-]{1,64}$")

    @property
    def restricted(self):
        return (
            self.channel is not None
            or self.notice_only
            or self.preview_only
            or self.artifact_only
            or self.review_owner is not None
        )

    @property
    def owner(self):
        return self.tenant, self.user


class Start(Input):
    mcp_roots: Roots | None = None
    mcp_sampling: str | None = Field(default=None, min_length=1, max_length=256)
    mcp: str | None = Field(default=None, pattern=r"^[\w.-]{1,64}$")
    continuity: Continuity | None = None
    partial_output: bool = False
    memory: MemoryPage | None = None
    task: Assignment | None = None
    planning: bool = False
    allow_questions: bool = False
    workspace: bool = False
    browser: bool = False
    browser_interactions: bool = False
    browser_collection: bool = False
    browser_upload: bool = False
    desktop: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    prompt: str = Field(min_length=1, max_length=4096)
    max_tool_calls: int = Field(default=1, ge=1, le=MAX_TOOL_CALLS)
    limits: Limits = Field(default_factory=Limits)
    repair: Repair | None = None
    required_steps: list[RequiredStep] = Field(default_factory=list, max_length=MAX_TOOL_CALLS)
    required_checks: list[RequiredCheck] = Field(default_factory=list, max_length=MAX_TOOL_CALLS)
    exact_result: ExactResult | None = None
    required_reads: list[Read] = Field(default_factory=list, max_length=MAX_TOOL_CALLS)


class Workspace(Input):
    if_version: int = Field(ge=0, lt=2**63 - 1)
    files: dict[str, str]
    git_source: GitSource | None = None


class Submission(Input):
    mode: str
    request: Start
    initial: Workspace | None = None


class Document(Input):
    content: str = Field(min_length=1, max_length=8192)
    if_version: int = Field(ge=0)


class BranchPoint(Input):
    event_id: str
    cursor: int = Field(gt=0, lt=2**63)
    kind: str
    generation: int = Field(ge=0)
    version: int = Field(ge=0)
    digest: str
    image: str
    unconfirmed_call: str | None


class Pause(Input):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")


class Receipt(Input):
    event_id: str = Field(min_length=1, max_length=64)


class Answer(Input):
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    text: str = Field(min_length=1, max_length=2048)


class MCPAnswer(Input):
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    action: Literal["accept", "decline", "cancel"]
    content: dict[str, str] | None = Field(default=None, max_length=8)


class Revision(Input):
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    args: dict


class TaskReview(Input):
    summary: str | None = Field(default=None, min_length=1, max_length=256)
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    accept: bool


class SubmissionDecision(Input):
    digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    approve: bool


class Decision(SubmissionDecision):
    background: bool = False


def create_app(
    store: Store,
    principals: list[Principal],
    gateway: Gateway | None = None,
    *,
    mode: str = "demo",
    embedded_worker: bool = True,
    tracing=None,
    receivers: tuple[Receiver, ...] = (),
    workstation: str | None = None,
    pair: Pair | None = None,
    admission_key: str | None = None,
) -> FastAPI:
    credentials = {p.token.get_secret_value(): p for p in principals}
    if (
        not credentials
        or any(
            (p.approve or p.revise)
            and p.restricted
            or sum(
                [
                    p.notice_only,
                    p.preview_only,
                    p.artifact_only,
                    p.review_owner is not None,
                    p.channel is not None,
                ]
            )
            > 1
            for p in principals
        )
        or len(credentials) != len(principals)
        or len({(p.owner, p.id) for p in principals}) != len(principals)
        or any(p.id in credentials for p in principals)
        or any(not (key.isascii() and key.isprintable()) or " " in key for key in credentials)
    ):
        raise ValueError("Invalid or duplicate runtime credential")
    if workstation is not None and (
        not re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", workstation)
        or not store.workspace_image
        or len({p.owner for p in principals}) != 1
        or {p.approve for p in principals} != {False, True}
        or any(p.restricted for p in principals)
        or store.devices
        or receivers
    ):
        raise ValueError("Workstation requires a single owner, KVM and separate roles")
    if pair:
        if not store.workspace_image:
            raise ValueError("Transfers require KVM")
        pair.check(workstation, principals)
    submissions = Submissions(store, receivers, principals)
    if store and store.devices:
        if embedded_worker or mode != "agent":
            raise ValueError("Desktops require a separate agent worker")
        for device in store.devices.values():
            members = {
                p.id: p
                for p in principals
                if p.owner == (device.tenant, device.user) and not p.restricted
            }
            if (
                device.requester not in members
                or members[device.requester].approve
                or device.approver not in members
                or not members[device.approver].approve
            ):
                raise ValueError("Desktop requires separate request and approval credentials")
    stop = Event()
    if mode not in MODES or (gateway is None) != (mode == "demo"):
        raise ValueError("Mode and model gateway disagree")
    if store and store.workspace_image and (embedded_worker or mode != "agent"):
        raise ValueError("Workspaces require a separate agent worker")
    if embedded_worker:
        worker = Thread(target=Worker(store, gateway, mode).serve, args=(stop,), daemon=True)

    @asynccontextmanager
    async def lifespan(app):
        if embedded_worker:
            worker.start()
        try:
            yield
        finally:
            stop.set()
            if embedded_worker:
                worker.join(timeout=3)
            if tracing is not None:
                await asyncio.to_thread(tracing.force_flush, timeout_millis=5000)

    app = FastAPI(
        telemetry={"auto_configure": False, "tracing": False, "metrics": False, "logs": False},
        title="Polyagent Runtime",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
    )

    if admission_key is not None:
        if (
            not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", admission_key)
            or admission_key in credentials
            or any(admission_key == principal.id for principal in principals)
        ):
            raise ValueError("Use a separate admission monitor key")
        expected = ("Bearer " + admission_key).encode("ascii")

        # Register only this operator endpoint outside the owner routes.
        @app.get("/metrics/admissions", include_in_schema=False)
        async def admission_metrics(request: Request):
            headers = request.headers.getlist("authorization")
            if len(headers) != 1 or not compare_digest(headers[0].encode("latin-1"), expected):
                return Response(status_code=401)
            started, attempts, outcomes = store.admissions.snapshot()
            lines = [
                "# TYPE polyagent_admission_started_seconds gauge",
                f"polyagent_admission_started_seconds {started}",
                "# TYPE polyagent_admission_attempts_total counter",
                f"polyagent_admission_attempts_total {attempts}",
                "# TYPE polyagent_admission_outcomes_total counter",
            ]
            for outcome, count in outcomes.items():
                lines.append(f'polyagent_admission_outcomes_total{{outcome="{outcome}"}} {count}')
            return Response(
                "\n".join(lines) + "\n",
                headers={
                    "Cache-Control": "no-store",
                    "Content-Type": "text/plain; version=0.0.4; charset=utf-8",
                },
            )

    app.router.route_class = RequestRoute
    app.state.workstation = workstation

    def identify(request: Request) -> Principal:
        values = request.headers.getlist("authorization")
        if len(values) == 1 and values[0].isascii():
            for key, principal in credentials.items():
                if compare_digest(values[0], "Bearer " + key):
                    return principal
        raise HTTPException(status_code=401, detail="unauthorized")

    def authenticate(request: Request) -> Principal:
        principal = identify(request)
        if principal.review_owner:
            raise HTTPException(403, "review_only")
        if principal.artifact_only:
            raise HTTPException(403, "artifact_only")
        if principal.preview_only:
            raise HTTPException(403, "preview_only")
        return principal

    app.state.identify = identify
    Caller = Annotated[Principal, Depends(authenticate)]

    @app.exception_handler(RequestValidationError)
    async def bad_request(request, exc):
        return JSONResponse({"detail": "invalid_request"}, status_code=422)

    @app.exception_handler(StorageError)
    async def denied(request, exc):
        if str(exc) == "tenant_budget":
            return JSONResponse({"detail": "tenant_budget"}, status_code=429)
        if str(exc) == "queue_full":
            return JSONResponse(
                {"detail": "queue_full"}, status_code=429, headers={"Retry-After": "1"}
            )
        status = {
            "not_found": 404,
            "conflict": 409,
            "recipient_mismatch": 403,
            "role_mismatch": 403,
            "policy_access": 403,
            "policy_tool": 403,
            "policy_source": 403,
            "policy_reviewer": 403,
            "policy_changed": 409,
            "memory_changed": 409,
            "context_changed": 409,
            "unresolved_effect": 409,
            "guest_cleanup_pending": 409,
            "time_limit": 410,
            "expired": 410,
        }.get(str(exc), 422)
        return JSONResponse({"detail": str(exc)}, status_code=status)

    @app.exception_handler(DatabaseError)
    async def unavailable(request, exc):
        return JSONResponse({"detail": "storage_unavailable"}, status_code=503)

    @app.get("/health/live")
    def live():
        return {"status": "live"}

    @app.get("/health/ready")
    def ready():
        try:
            store.check(worker=embedded_worker)
            if gateway:
                store.check_gateway(gateway, role="api")
        except (StorageError, GatewayError, DatabaseError):
            raise HTTPException(503, "dependency_unavailable") from None
        if embedded_worker and not worker.is_alive():
            raise HTTPException(503, "worker_unavailable")
        return {
            "status": "ready",
            "mode": mode,
            "worker": "embedded" if embedded_worker else "external",
        }

    if any(p.channel for p in principals):
        if mode != "agent":
            raise ValueError("Channel devices require agent mode")

        @app.post("/channel")
        def channel(body: channels.Envelope, caller: Caller):
            return channels.handle(store, caller, body)

    if mode == "agent" and not workstation:

        @app.post("/runs/{run_id}/remote", status_code=201)
        def remote_proposal(run_id: UUID, body: remote.Proposal, caller: Caller):
            return remote.propose(
                store,
                caller,
                str(run_id),
                body,
                {p.id for p in principals if p.owner == caller.owner and p.notice_only},
            )

        @app.get("/remote/{key}")
        def remote_view(key: remote.Digest, caller: Caller):
            return remote.inspect(store, caller, key)

        @app.post("/remote/{key}/review", status_code=204)
        def remote_decision(key: remote.Digest, body: remote.Decision, caller: Caller):
            remote.decide(store, caller, key, body)

        @app.post("/remote/{key}/actions")
        def remote_action(key: remote.Digest, body: remote.Action, caller: Caller):
            return remote.perform(
                store,
                caller,
                key,
                body,
                {p.id for p in principals if p.owner == caller.owner and p.notice_only},
            )

        @app.post("/remote/{key}/notice", status_code=204)
        def remote_notice(key: remote.Digest, body: dict, caller: Caller):
            remote.notify(store, caller, key, body)

    @app.post("/sessions", status_code=201)
    def create_session(caller: Caller):
        return {"id": store.create_session(caller.owner)}

    @app.get("/sessions/{session_id}/workspace")
    def snapshot(session_id: UUID, caller: Caller, version: int | None = None):
        return store.workspace(caller.owner, str(session_id), version)

    @app.get("/sessions/{session_id}/workspace/diff")
    def compare(session_id: UUID, caller: Caller, base: int, target: int):
        return store.workspace_diff(caller.owner, str(session_id), base, target)

    @app.put("/sessions/{session_id}/workspace")
    def upload(session_id: UUID, body: Workspace, caller: Caller):
        return store.put_workspace(
            caller.owner, str(session_id), body.files, body.if_version, body.git_source
        )

    @app.post("/runs/{run_id}/procedures", status_code=201)
    def propose_procedure(run_id: UUID, body: procedures.Proposal, caller: Caller):
        return procedures.propose(store, caller, str(run_id), body)

    @app.get("/procedures/{revision}")
    def inspect_procedure(revision: str, caller: Caller):
        return procedures.inspect(store, caller, revision)

    @app.post("/procedures/{revision}/review", status_code=204)
    def publish_procedure(revision: str, body: procedures.Decision, caller: Caller):
        procedures.decide(store, caller, revision, body)

    @app.post("/procedures/{revision}/runs", status_code=202)
    def start_procedure(
        revision: str,
        body: procedures.Execution,
        caller: Caller,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
    ):
        if mode != "agent":
            raise HTTPException(409, "mode_mismatch")
        return procedures.start(store, caller, revision, body, idempotency_key)

    @app.post("/runs/{run_id}/memory-changes", status_code=201)
    def propose_memory(run_id: UUID, body: memory.Change, caller: Caller):
        return memory.propose(store, caller, str(run_id), body)

    @app.get("/runs/{run_id}/memory-changes/{change_id}")
    def inspect_memory(run_id: UUID, change_id: str, caller: Caller):
        return memory.inspect(store, caller, str(run_id), change_id)

    @app.post("/runs/{run_id}/memory-changes/{change_id}/review", status_code=204)
    def decide_memory(run_id: UUID, change_id: str, body: memory.Review, caller: Caller):
        memory.decide(store, caller, str(run_id), change_id, body)

    @app.post("/memories/search")
    def search_memory(body: MemoryPage, caller: Caller):
        if not body.search:
            raise HTTPException(422, "invalid_request")
        return store.memory_index(caller.owner, caller.id, body)

    @app.get("/runs/{run_id}/citations")
    def citations(run_id: UUID, caller: Caller):
        return store.citations(caller.owner, str(run_id))

    @app.get("/memories")
    def index(
        caller: Caller, project: str | None = None, after: str | None = None, limit: int = 16
    ):
        try:
            page = MemoryPage(project=project, after=after, limit=limit)
        except ValueError:
            raise HTTPException(422, "invalid_request") from None
        return store.memory_index(caller.owner, caller.id, page)

    @app.put("/memories/{filename}")
    def put(filename: str, doc: Document, caller: Caller):
        version = store.put_memory(
            caller.owner, "/memories/" + filename, doc.content, doc.if_version
        )
        return {"version": version}

    @app.get("/memories/{filename}/origin")
    def memory_origin(filename: str, caller: Caller):
        return memory.origin(store, caller, "/memories/" + filename)

    @app.get("/memories/{filename}")
    def get(filename: str, caller: Caller):
        return store.read_memory(caller.owner, "/memories/" + filename)

    def reviewers(caller):
        return frozenset(
            p.id for p in credentials.values() if p.owner == caller.owner and p.approve
        )

    @app.get("/sessions/{session_id}/runs")
    def list_session_runs(
        session_id: UUID,
        caller: Caller,
        active_only: bool = False,
        before: int | None = None,
        limit: int = 20,
    ):
        return store.session_runs(
            caller.owner,
            str(session_id),
            active_only=active_only,
            before=before,
            limit=limit,
        )

    @app.post("/sessions/{session_id}/runs", status_code=202)
    def start(
        session_id: UUID,
        body: Start,
        caller: Caller,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
    ):
        return {"id": enqueue(str(session_id), body, caller, idempotency_key)}

    if pair and workstation:

        @app.post("/runs/{run_id}/transfer")
        def export(run_id: UUID, body: Offer, caller: Caller):
            return pair.export(store, caller, str(run_id), body)

        @app.get("/runs/{run_id}/transfer/inquiry")
        def inquire_transfer(run_id: UUID, caller: Caller):
            return pair.inquiry(store, caller, str(run_id))

        @app.post("/runs/{run_id}/transfer/receipt")
        def confirm_transfer(run_id: UUID, body: Signed, caller: Caller):
            return pair.confirm(store, caller, str(run_id), body)

        @app.get("/runs/{run_id}/transfer")
        def transfer_status(run_id: UUID, caller: Caller):
            return store.transfer_status(caller.owner, str(run_id))

    if pair and not workstation:

        @app.get("/arrival")
        def identify_receiver(caller: Caller):
            pair.authorize(caller, False)
            return pair.target(store, gateway)

        @app.post("/arrival/receipt")
        def recover_transfer(body: Signed, caller: Caller):
            return pair.recover(store, caller, body)

        @app.post("/arrival", status_code=202)
        def receive_transfer(body: Signed, caller: Caller):
            return pair.receive(store, gateway, caller, body)

    @app.get("/workstation")
    def profile(caller: Caller):
        if not workstation:
            raise HTTPException(404, "not_found")
        with store._transaction("api", caller.owner):
            pass
        return {
            "name": workstation,
            "owner": list(caller.owner),
            "caller": caller.id,
            "approve": caller.approve,
            "destination": gateway.destination,
            "image": store.workspace_image,
        }

    @app.post("/workstation/runs", status_code=202)
    def local_submission(
        body: Selection,
        caller: Caller,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
    ):
        target = profile(caller)
        if caller.approve:
            raise HTTPException(403, "requester_required")
        if body.target != _digest(target):
            raise HTTPException(409, "target_changed")
        try:
            body.check()
        except ValueError:
            raise HTTPException(422, "invalid_selection") from None
        context = {
            **target,
            "binding": body.binding,
            "labels": body.labels,
            "classification": body.classification,
        }
        run_id = store.enqueue(
            caller.owner,
            None,
            idempotency_key,
            body.prompt,
            mode,
            recipient=caller.id,
            workspace=True,
            initial_files=body.files,
            workstation=context,
            max_tool_calls=body.max_tool_calls,
        )
        return {"id": run_id, "session_id": store.get_run(caller.owner, run_id)["session_id"]}

    @app.post("/runs", status_code=202)
    def submit(
        body: Submission,
        caller: Caller,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
    ):
        if body.mode != mode:
            raise HTTPException(409, "mode_mismatch")
        if body.initial and body.initial.if_version != 0:
            raise HTTPException(409, "input_version")
        run_id = enqueue(None, body.request, caller, idempotency_key, body.initial)
        return {"id": run_id, "session_id": store.get_run(caller.owner, run_id)["session_id"]}

    def enqueue(session_id, body, caller, idempotency_key, initial=None):
        if body.task and not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        return store.enqueue(
            caller.owner,
            session_id,
            idempotency_key,
            body.prompt,
            mode,
            recipient=caller.id,
            initial_files=initial.files if initial else None,
            git_source=initial.git_source if initial else None,
            partial_output=body.partial_output,
            memory=body.memory,
            checkpoint=body.continuity,
            planning=body.planning,
            task=body.task,
            eligible=reviewers(caller) if body.task else frozenset(),
            max_tool_calls=body.max_tool_calls,
            workspace=body.workspace,
            browser=body.browser,
            browser_interactions=body.browser_interactions,
            browser_collection=body.browser_collection,
            browser_upload=body.browser_upload,
            desktop_name=body.desktop,
            mcp=body.mcp,
            mcp_roots=body.mcp_roots,
            mcp_sampling=body.mcp_sampling,
            allow_questions=body.allow_questions,
            repair=body.repair,
            required_steps=body.required_steps,
            required_checks=body.required_checks,
            limits=body.limits,
            exact_result=body.exact_result,
            required_reads=[item.model_dump() for item in body.required_reads],
        )

    @app.get("/runs/{run_id}/tasks")
    def tasks(run_id: UUID, caller: Caller):
        return store.tasks(caller.owner, str(run_id))

    @app.post("/runs/{run_id}/revisions")
    def confirm_plan(run_id: UUID, body: PlanRevision, caller: Caller):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        eligible = reviewers(caller)
        for task in body.tasks:
            if (duty := task.delegation) and not {duty.reviewer, duty.assignee} <= eligible:
                raise HTTPException(422, "invalid_delegation")
        return store.confirm_plan(caller.owner, str(run_id), body, caller.id)

    @app.post("/runs/{run_id}/control")
    def control_plan(run_id: UUID, body: PlanControl, caller: Caller):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        return store.control_plan(caller.owner, str(run_id), body, caller.id)

    @app.post("/runs/{run_id}/review", status_code=204)
    def review_task(run_id: UUID, body: TaskReview, caller: Caller):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        store.review_task(
            caller.owner, str(run_id), body.digest, body.accept, caller.id, summary=body.summary
        )

    @app.get("/inbox")
    def inbox(caller: Caller, after: UUID | None = None, limit: int = 50):
        return store.pending_delivery(caller.owner, caller.id, str(after) if after else None, limit)

    @app.get("/inbox/overdue")
    def overdue(caller: Caller, seconds: int, after: UUID | None = None, limit: int = 50):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        return store.delivery_alerts(
            caller.owner, caller.id, seconds, str(after) if after else None, limit
        )

    @app.post("/runs/{run_id}/receipt", status_code=204)
    def acknowledge(run_id: UUID, body: Receipt, caller: Caller):
        store.acknowledge(caller.owner, str(run_id), caller.id, body.event_id)

    @app.get("/runs/{run_id}")
    def run(run_id: UUID, caller: Caller, observations: bool = False):
        return store.get_run(caller.owner, str(run_id), observations=observations)

    @app.get("/runs/{run_id}/summary")
    def arrival_summary(run_id: UUID, caller: Caller):
        return sharing.summary(store, caller.owner, str(run_id))

    @app.post("/runs/{run_id}/shares")
    def offer_share(run_id: UUID, body: sharing.Share, caller: Caller):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        if not any(
            p.owner == (caller.tenant, body.viewer_user)
            and p.id == body.viewer
            and p.review_owner == caller.user
            for p in principals
        ):
            raise HTTPException(422, "invalid_viewer")
        return sharing.share(store, caller.owner, str(run_id), caller.id, body)

    @app.delete("/runs/{run_id}/shares/{share_id}", status_code=204)
    def revoke_share(run_id: UUID, share_id: UUID, caller: Caller):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        sharing.revoke(store, caller.owner, str(run_id), share_id.hex, caller.id)

    @app.get("/runs/{run_id}/shares/{share_id}")
    def read_share(run_id: UUID, share_id: UUID, request: Request, response: Response):
        viewer = identify(request)
        if not viewer.review_owner:
            raise HTTPException(403, "viewer_required")
        if (
            request.scope["query_string"]
            or request.scope["raw_path"] != f"/runs/{run_id}/shares/{share_id.hex}".encode()
        ):
            raise HTTPException(400, "invalid_request")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return sharing.read(store, viewer, str(run_id), share_id.hex)

    @app.get("/runs/{run_id}/outputs/{step}/{stream}")
    def command_output(
        run_id: UUID, step: int, stream: str, caller: Caller, offset: int = 0, length: int = 2048
    ):
        try:
            page = ReadOutput(step=step, stream=stream, offset=offset, length=length)
        except ValueError:
            raise HTTPException(422, "invalid_request") from None
        return store.output_page(caller.owner, str(run_id), page)

    @app.get("/runs/{run_id}/workspace")
    def run_workspace(run_id: UUID, caller: Caller):
        return store.run_workspace(caller.owner, str(run_id))

    @app.get("/runs/{run_id}/git-handoff")
    def git_handoff(run_id: UUID, caller: Caller):
        return store.run_workspace(caller.owner, str(run_id), git=True)

    @app.get("/runs/{run_id}/branch-points")
    def branch_points(run_id: UUID, caller: Caller, after: int = 0, limit: int = 20):
        return store.branch_points(caller.owner, str(run_id), after, limit)

    @app.post("/runs/{run_id}/branches", status_code=201)
    def branch(
        run_id: UUID,
        body: BranchPoint,
        caller: Caller,
        idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
    ):
        return store.branch(
            caller.owner, str(run_id), idempotency_key, body.model_dump(), caller.id
        )

    @app.get("/sessions/{session_id}/origin")
    def origin(session_id: UUID, caller: Caller):
        return store.branch_origin(caller.owner, str(session_id))

    @app.get("/runs/{run_id}/events")
    def events(
        run_id: UUID, caller: Caller, after: int = 0, last_event_id: int | None = Header(None)
    ):
        cursor = after if last_event_id is None else last_event_id
        rows = store.events(caller.owner, str(run_id), cursor)
        # A bounded replay. Clients reconnect with the last sequence number.
        body = "".join(
            f"id: {row['seq']}\nevent: {row['kind']}\ndata: {json.dumps(row)}\n\n" for row in rows
        )
        return Response(body, media_type="text/event-stream", headers={"Cache-Control": "no-store"})

    @app.get("/runs/{run_id}/submissions")
    def list_submissions(run_id: UUID, caller: Caller):
        return submissions.list(caller, str(run_id))

    @app.post("/runs/{run_id}/submissions", status_code=201)
    def propose_submission(run_id: UUID, caller: Caller):
        return submissions.propose(caller, str(run_id))

    @app.post("/runs/{run_id}/submissions/{original}/compensation", status_code=201)
    def compensate(run_id: UUID, original: UUID, caller: Caller):
        return submissions.propose(caller, str(run_id), str(original))

    @app.post("/submissions/{identifier}/decision")
    def decide_submission(identifier: UUID, body: SubmissionDecision, caller: Caller):
        return submissions.decide(caller, str(identifier), body.digest, body.approve)

    @app.post("/submissions/{identifier}/reconcile")
    def reconcile_submission(identifier: UUID, caller: Caller):
        return submissions.reconcile(caller, str(identifier))

    @app.get("/sessions/{session_id}/artifacts")
    def artifact_history(
        session_id: UUID,
        caller: Caller,
        name: str | None = None,
        before: int | None = None,
        limit: int = 20,
    ):
        return store.artifact_history(caller.owner, str(session_id), name, before, limit)

    @app.get("/artifacts")
    def owner_artifacts(
        caller: Caller, name: str | None = None, before: UUID | None = None, limit: int = 20
    ):
        return store.artifact_history(
            caller.owner, None, name, str(before) if before else None, limit
        )

    @app.post("/artifacts/retire", status_code=204)
    def retire_versions(body: Retirement, caller: Caller):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        store.retire_versions(caller.owner, body, caller.id)

    @app.post("/artifacts/{artifact_id}/grants", status_code=201)
    def grant_artifact(artifact_id: UUID, body: Grant, caller: Caller):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        if not any(
            p.owner == caller.owner and p.id == body.viewer and p.artifact_only for p in principals
        ):
            raise HTTPException(422, "invalid_viewer")
        grant = store.grant_artifact(caller.owner, str(artifact_id), body, caller.id)
        return {**grant, "path": f"/artifacts/{artifact_id}/grants/{grant['id']}"}

    @app.delete("/artifacts/{artifact_id}/grants/{grant_id}", status_code=204)
    def revoke_artifact(artifact_id: UUID, grant_id: UUID, caller: Caller):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        store.revoke_artifact(caller.owner, str(artifact_id), grant_id.hex, caller.id)

    @app.delete("/artifacts/{artifact_id}", status_code=204)
    def retire_artifact(artifact_id: UUID, caller: Caller):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        store.revoke_artifact(caller.owner, str(artifact_id), None, caller.id)

    @app.get("/artifacts/{artifact_id}/grants/{grant_id}")
    def read_artifact(artifact_id: UUID, grant_id: UUID, request: Request):
        viewer = identify(request)
        if not viewer.artifact_only:
            raise HTTPException(403, "viewer_required")
        if (
            request.scope["query_string"]
            or "range" in request.headers
            or "transfer-encoding" in request.headers
            or request.headers.get("content-length", "0") != "0"
            or request.scope["raw_path"]
            != f"/artifacts/{artifact_id}/grants/{grant_id.hex}".encode()
            or "upgrade" in request.headers
        ):
            raise HTTPException(400, "invalid_request")
        data, ref = store.read_artifact(viewer.owner, str(artifact_id), grant_id.hex, viewer.id)
        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": f'attachment; filename="{ref["name"]}"',
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; sandbox",
                "Referrer-Policy": "no-referrer",
                "X-Artifact-SHA256": ref["sha256"],
            },
        )

    @app.get("/jobs")
    def jobs(caller: Caller, after: UUID | None = None, limit: int = 50):
        return store.jobs(caller.owner, after=str(after) if after else None, limit=limit)

    @app.get("/runs/{run_id}/jobs")
    def run_jobs(run_id: UUID, caller: Caller):
        return store.jobs(caller.owner, run_id=str(run_id))

    @app.post("/runs/{run_id}/previews", status_code=201)
    def grant_preview(run_id: UUID, body: Preview, caller: Caller):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        if not any(
            p.owner == caller.owner and p.id == body.viewer and p.preview_only for p in principals
        ):
            raise HTTPException(422, "invalid_viewer")
        expires = store.grant_preview(caller.owner, str(run_id), body, caller.id)
        return {"path": f"/runs/{run_id}/previews/{body.id}", "expires_at": expires}

    @app.delete("/runs/{run_id}/previews/{grant_id}", status_code=204)
    def revoke_preview(run_id: UUID, grant_id: str, caller: Caller):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        if not re.fullmatch(r"[a-f0-9]{32}", grant_id):
            raise HTTPException(422, "invalid_preview")
        store.revoke_preview(caller.owner, str(run_id), grant_id, caller.id)

    @app.get("/runs/{run_id}/previews/{grant_id}")
    def view_preview(run_id: UUID, grant_id: str, request: Request):
        viewer = identify(request)
        if not viewer.preview_only:
            raise HTTPException(403, "viewer_required")
        if (
            not re.fullmatch(r"[a-f0-9]{32}", grant_id)
            or request.scope["query_string"]
            or "upgrade" in request.headers
            or "transfer-encoding" in request.headers
            or request.headers.get("content-length", "0") != "0"
            or request.scope["raw_path"] != f"/runs/{run_id}/previews/{grant_id}".encode()
        ):
            raise HTTPException(422, "invalid_preview")
        text = store.read_preview(viewer.owner, str(run_id), grant_id, viewer.id)
        return JSONResponse(
            {"text": text},
            headers={
                "Content-Security-Policy": "sandbox; default-src 'none'; frame-ancestors 'none'",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )

    @app.post("/runs/{run_id}/terminal", status_code=202)
    def control(run_id: UUID, body: Control, caller: Caller):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        store.terminal_input(caller.owner, str(run_id), body, caller.id)
        return {"id": body.id}

    @app.post("/runs/{run_id}/pause", responses={202: {}})
    def pause(run_id: UUID, body: Pause, caller: Caller):
        status = store.pause(caller.owner, str(run_id), body.id, caller.id)
        return JSONResponse(
            {"id": body.id, "status": status}, status_code=202 if status == "pausing" else 200
        )

    @app.post("/runs/{run_id}/resume", status_code=204)
    def resume(run_id: UUID, body: Pause, caller: Caller):
        store.resume(caller.owner, str(run_id), body.id, caller.id)

    @app.post("/runs/{run_id}/cancel", status_code=204, responses={202: {}})
    def cancel(run_id: UUID, caller: Caller):
        if store.cancel(caller.owner, str(run_id)):
            return Response(status_code=202, headers={"Location": f"/runs/{run_id}/jobs"})
        return Response(status_code=204)

    @app.post("/runs/{run_id}/mcp/answer", status_code=204)
    def mcp_answer(run_id: UUID, body: MCPAnswer, caller: Caller):
        store.mcp_input(caller.owner, str(run_id), caller.id, body.model_dump())

    @app.post("/runs/{run_id}/mcp/decision", status_code=204)
    def mcp_decision(run_id: UUID, body: SubmissionDecision, caller: Caller):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        store.mcp_input(caller.owner, str(run_id), caller.id, body.model_dump())

    @app.post("/questions/{question_id}/answer", status_code=204)
    def answer(question_id: UUID, body: Answer, caller: Caller):
        store.answer(caller.owner, str(question_id), body.digest, body.text, caller.id)

    @app.post("/approvals/{approval_id}/revise", status_code=201)
    def revise(approval_id: UUID, body: Revision, caller: Caller):
        if not caller.revise:
            raise HTTPException(403, "revision_forbidden")
        return store.revise(caller.owner, str(approval_id), body.digest, body.args, caller.id)

    @app.post("/approvals/{approval_id}/decision", status_code=204)
    def decide(approval_id: UUID, body: Decision, caller: Caller):
        if not caller.approve:
            raise HTTPException(403, "approval_forbidden")
        if workstation and body.background:
            raise HTTPException(403, "foreground_only")
        store.decide(
            caller.owner,
            str(approval_id),
            body.digest,
            body.approve,
            caller.id,
            background=body.background,
        )

    return app
