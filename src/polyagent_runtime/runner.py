"""One claim at a time. No local queue or session data survives a claim."""

import json
import logging
import os
from threading import Event
from uuid import uuid4

from psycopg import Error as DatabaseError
from pydantic import ValidationError

from . import desktop, mcp_calls, mcp_client, mcp_tasks
from . import workspace as ws
from .authorization import APPROVAL_SECONDS
from .executor import Executor
from .gateway import Gateway, GatewayError, Overload, TokenDetail
from .harness import Usage, invoke
from .storage import MODES, LimitExceeded, RunPaused, StorageError, Store
from .telemetry import span

logger = logging.getLogger(__name__)


def _requested_call(target, policy):
    """The caller already resolved a single operation. It still requires approval."""
    call = {"name": target["tool"], "id": str(uuid4())}
    if target["tool"] == "read_output":
        args = {k: target[k] for k in ws.ReadOutput.model_fields}
        return {**call, "args": args, "policy": ws.POLICY}
    if target["tool"] == "read_document":
        return {**call, "path": target["path"], "version": target["version"], "policy": policy}
    args = {
        "kind": "tools",
        "name": target["name"],
        "arguments_json": json.dumps(
            target["arguments"], ensure_ascii=False, separators=(",", ":")
        ),
    }
    return {**call, "args": args, "policy": mcp_calls.POLICY}


class _RunGateway:
    """Account each outbound request, including a correction or an interrupted stream."""

    def __init__(self, gateway, store, run, generation, *, partial=False, usage=None):
        self.usage = usage
        self.partial = partial
        self.gateway, self.store = gateway, store
        self.run, self.generation = run, generation

    def complete(self, *args, sampling=None, **kwargs):
        definitions = kwargs.get("tools") or []
        pinned = getattr(self.gateway, "cache_partition_deployment", None)
        destination = None
        try:
            with self.store.model_probe(
                self.gateway.destination, run_id=self.run, deployment=pinned
            ) as governed:
                if governed:
                    destination = self.gateway.deployment()
        except GatewayError:
            # A missing or unpinned deployment still produces a denial under installed policy.
            destination = None
        menu = None
        if any(d["function"]["name"] == mcp_calls.NAME for d in definitions):
            menu = self.store.mcp_menu(self.run, self.generation, args[0])
            definitions = [
                {
                    **d,
                    "function": {
                        **d["function"],
                        "description": d["function"]["description"] + " Entries: " + menu,
                    },
                }
                if d["function"]["name"] == mcp_calls.NAME
                else d
                for d in definitions
            ]

        def admit(gateway, target, replacement=None):
            route_pin = getattr(gateway, "cache_partition_deployment", None)
            if route_pin is not None:
                if replacement:
                    raise GatewayError("cache_partition_unsupported")
                if target is not None and target.get("deployment") != route_pin:
                    target = None
            temperature = (
                gateway.sampling_temperature(
                    tools=definitions or None,
                    tool_choice=kwargs.get("tool_choice"),
                    deployment=target["deployment"],
                    alternate=bool(replacement),
                )
                if target
                else None
            )
            need_partition = not replacement and route_pin is not None
            return self.store.begin_model(
                self.run,
                self.generation,
                target,
                args[0],
                {d["function"]["name"] for d in definitions},
                menu=menu,
                sampling=sampling,
                replacement=replacement,
                temperature=temperature,
                cache_partition=need_partition,
            )

        admitted = admit(self.gateway, destination)
        try:
            return self._attempt(
                self.gateway, destination, admitted, definitions, args, kwargs.copy()
            )
        except Overload as refusal:
            ordinal, version, names, frame = admitted
            alternate = self.gateway.alternate
            if not (version and alternate and self.usage is not None) or sampling or frame:
                raise
            self.usage.add(None)
            self.store.renew(self.run, self.generation, 120)
            permit = self.store.alternate(
                self.run,
                self.generation,
                ordinal,
                version,
                str(refusal),
                alternate.destination,
                args[0],
                [d for d in definitions if d["function"]["name"] in names],
                kwargs.get("tool_choice"),
                kwargs["max_tokens"],
            )
            if permit is None or pinned is not None:
                raise

        def guard():
            return self.store.model_probe(alternate.destination, version=version, run_id=self.run)

        alternate.check(guard=guard)
        with guard():
            target = alternate.deployment()
        return self._attempt(
            alternate,
            target,
            admit(alternate, target, permit),
            definitions,
            args,
            kwargs.copy(),
            alternate=True,
        )

    def _attempt(
        self, gateway, destination, admitted, definitions, args, kwargs, *, alternate=False
    ):
        ordinal, version, names, frame = admitted
        cache_partition = getattr(admitted, "cache_partition", None)
        if version:
            kwargs["deployment"] = destination["deployment"]
            kwargs["upstream"] = destination["upstream"]
        if cache_partition is not None:
            kwargs["cache_partition"] = cache_partition
        if frame:
            kwargs["frame"] = frame
        publication_error = None
        if self.partial and version and (not definitions or kwargs.get("tool_choice") == "none"):
            # The first complete text delta goes out promptly. Group later deltas
            # to bound writes. The terminal event always contains the whole answer.
            pending = ""
            offset = 0

            def emit(text):
                nonlocal pending, offset, publication_error
                if publication_error is not None:
                    return
                if offset + len(pending) + len(text) > 8192:
                    publication_error = StorageError("response_limit")
                    return
                pending += text
                if not offset or len(pending) >= 128:
                    try:
                        self.store.partial_text(
                            self.run, self.generation, ordinal, version, offset, pending
                        )
                    except StorageError as exc:
                        # Fence publication immediately. Drain this bounded response
                        # for metering, then surface the error without accepting text.
                        publication_error = exc
                        return
                    offset += len(pending)
                    pending = ""

            kwargs["on_text"] = emit
        if version and definitions:
            kwargs["tools"] = [d for d in definitions if d["function"]["name"] in names]
        if alternate:
            kwargs["alternate"] = True
        temperature = gateway.sampling_temperature(
            tools=kwargs.get("tools"),
            tool_choice=kwargs.get("tool_choice"),
            deployment=kwargs.get("deployment"),
            alternate=alternate,
        )
        attributes = {
            "runtime.attempts": ordinal,
            "gen_ai.provider.name": "litellm" if version else "openai_compatible",
        }
        if version:
            # The exact request model on a governed route is the deployment ID.
            attributes["gen_ai.request.model"] = destination["deployment"]
        if temperature is not None:
            attributes["gen_ai.request.temperature"] = temperature
        with span("chat", **attributes) as current:
            tokens = None
            detail = TokenDetail()
            response_id_sha256 = None
            try:
                response = gateway.complete(*args, **kwargs)
                tokens = response.usage_total
                detail = response.detail
                response_id_sha256 = response.response_id_sha256
                if publication_error is not None:
                    raise publication_error
                current.set_attribute("gen_ai.response.finish_reasons", [response.finish_reason])
                if version and response.call and response.call["name"] not in names:
                    raise GatewayError("policy_tool", tokens, detail, response_id_sha256)
                return response
            except GatewayError as exc:
                tokens = exc.usage
                detail = exc.detail
                response_id_sha256 = exc.response_id_sha256
                raise
            finally:
                current.set_attribute("runtime.usage_partial", tokens is None)
                if tokens is not None:
                    current.set_attribute("runtime.total_tokens", tokens)
                if not detail.invalid:
                    if detail.prompt_tokens is not None:
                        current.set_attribute("gen_ai.usage.input_tokens", detail.prompt_tokens)
                    if detail.completion_tokens is not None:
                        current.set_attribute(
                            "gen_ai.usage.output_tokens", detail.completion_tokens
                        )
                    if detail.cached_tokens is not None:
                        current.set_attribute(
                            "gen_ai.usage.cache_read.input_tokens", detail.cached_tokens
                        )
                try:
                    self.store.settle(
                        self.run,
                        self.generation,
                        ordinal,
                        tokens,
                        detail=detail,
                        policy_version=version,
                        response_id_sha256=response_id_sha256,
                    )
                except StorageError as exc:
                    if str(exc) == "policy_changed":
                        raise GatewayError(
                            "policy_changed", tokens, detail, response_id_sha256
                        ) from None
                    raise


class Worker:
    def __init__(
        self,
        store: Store,
        gateway: Gateway | None,
        mode: str = "demo",
        *,
        executor: Executor | None = None,
        background: bool = False,
    ):
        if background:
            if mode != "agent" or not executor or gateway is not None:
                raise ValueError("The supervisor needs an executor and no gateway")
        elif mode not in MODES or (gateway is None) != (mode == "demo"):
            raise ValueError("Mode and model gateway disagree")
        if store and (
            store.workspace_image != (executor.image if executor else None)
            or executor
            and mode != "agent"
        ):
            raise ValueError("Workspace image and executor disagree")
        self.background = background
        self.executor = executor
        self.store = store
        self.gateway = gateway
        self.mode = mode
        self.identity = str(uuid4())

    def once(self) -> bool:
        expired = self.store.expire_one(self.identity, self.mode)
        cancelled = (
            self.mode == "agent"
            and not self.background
            and bool(os.getenv("RUNTIME_MCP_CREDENTIALS"))
            and self.store.reap_mcp()
        )
        cleaned = False
        if self.executor:
            try:
                cleaned = self.store.reap_guest(self.executor)
            except StorageError as exc:
                # Leave the affected run fenced. Other sessions can still advance.
                logger.error("Guest cleanup pending (%s)", exc)
        job = self.store.claim(self.identity, 120, self.mode, background=self.background)
        if not job:
            return expired or cleaned or cancelled
        run, generation = job["id"], job["generation"]
        usage = Usage()

        def sample(messages, limit, admit):
            scoped = _RunGateway(self.gateway, self.store, run, generation)
            completion = scoped.complete(messages, max_tokens=limit, sampling=admit)
            if (
                completion.call
                or not completion.text
                or completion.finish_reason != "stop"
                or completion.usage_total is None
                or len(completion.text) > 4096
            ):
                raise StorageError("mcp_sample_invalid")
            return {
                "role": "assistant",
                "model": self.gateway.model,
                "content": {"type": "text", "text": completion.text},
                "stopReason": "endTurn",
            }

        def execute(call):
            if call["name"] == mcp_calls.NAME:
                return self.store.execute_mcp(run, generation, call, sample=sample)
            if call["name"] == "ask_user":
                return self.store.consume_answer(run, generation, call)
            if call["name"] in desktop.TOOLS:
                return self.store.execute_desktop(run, generation, call)
            if call["name"] == "read_document":
                return self.store.execute_read(run, generation, call)
            if not self.executor or not job["workspace_image"]:
                raise StorageError("workspace_disabled")
            result = self.store.execute_workspace(run, generation, call, self.executor)
            if job.get("required_steps") and not ws.observed_step(call["name"], result):
                raise StorageError("required_step_failed")
            return result

        def renew():
            self.store.renew(run, generation, 120)

        try:
            if job.get("destination") and self.gateway.destination != job["destination"]:
                raise StorageError("destination_changed")
            with span(
                "invoke_agent",
                deferred=(RunPaused, mcp_tasks.Waiting),
                **{
                    "gen_ai.provider.name": "polyagent_runtime",
                    "runtime.claim_seq": job["claim_seq"],
                    **({"runtime.plan_id": job["plan_id"]} if job["plan_id"] else {}),
                    "gen_ai.conversation.id": job["session_id"],
                    "runtime.run_id": run,
                    "runtime.policy_version": job["policy_version"],
                    "runtime.generation": generation,
                    "runtime.mode": job["mode"],
                },
            ):
                if self.background:
                    self.store.execute_workspace(run, generation, job["approved"], self.executor)
                    self.store.return_command(run, generation)
                    return True
                if answer := job.get("deferred"):
                    self.store.finish(
                        run,
                        generation,
                        answer["result"],
                        answer["usage"],
                        usage_partial=answer.get("usage_partial", False),
                    )
                    return True
                if target := job.get("exact_result"):
                    renew()
                    if not job["approved"]:
                        call = _requested_call(target, self.store.policy)
                        self.store.request_approval(run, generation, call, APPROVAL_SECONDS)
                        return True
                    execute(job["approved"])
                    self.store.finish(
                        run, generation, None, usage.total, usage_partial=usage.partial
                    )
                    return True
                if (
                    job.get("task")
                    and not job["approved"]
                    and job["max_tool_calls"] == 1
                    and job["check_commands"]
                ):
                    # The assignment permits only this one command.
                    call = self.store.pending_check(run, generation)
                    if not call:
                        raise StorageError("required_check_failed")
                    self.store.request_approval(
                        run, generation, call, APPROVAL_SECONDS, required_check=True
                    )
                    return True
                # The final approved step goes through the normal SDK replay so the
                # model sees the ordered observations before composing its answer.
                steps = job.get("required_steps")
                if steps and any(s.get("all_pages") for s in steps):
                    if job["approved"]:
                        execute(job["approved"])
                    steps = self.store.ordered_calls(run, generation)
                    # On the last step the SDK reopens the committed receipt.
                    # Unused page slots never become discretionary tool calls.
                    job["max_tool_calls"] = len(steps)
                elif steps and job["step"] < len(steps) and job["approved"]:
                    execute(job["approved"])
                if steps and job["step"] < len(steps):
                    step = steps[job["step"]]
                    call = {
                        "id": str(uuid4()),
                        "name": step["tool"],
                        "policy": ws.POLICY,
                        "args": step["args"],
                    }
                    self.store.request_approval(run, generation, call, APPROVAL_SECONDS)
                    return True
                if job.get("repair") and (
                    not job["approved"] or job["approved"]["name"] != "workspace_read"
                ):
                    # The check and the source path are already specified by the owner.
                    # Only the replacement requires a model proposal after the approved read.
                    approved = job["approved"]
                    result = execute(approved) if approved else None
                    call = self.store.pending_check(run, generation)
                    if job["step"] == 1 and ws.reproduced(job["repair"], result["command"]):
                        call = {
                            "id": str(uuid4()),
                            "name": "workspace_read",
                            "policy": ws.POLICY,
                            "args": {"path": job["repair"]["path"], "offset": 0},
                        }
                    if call:
                        self.store.request_approval(
                            run,
                            generation,
                            call,
                            APPROVAL_SECONDS,
                            required_check=call["name"] == "run_command",
                        )
                    else:
                        self.store.finish(run, generation, None, None)
                    return True
                if job.get("frame") or job.get("speech") or job.get("service_text"):
                    gateway = _RunGateway(self.gateway, self.store, run, generation)
                    messages = [{"role": "user", "content": job["prompt"]}]
                    if job.get("service_text"):
                        messages.insert(
                            0,
                            {
                                "role": "system",
                                "content": (
                                    "Your reply goes directly to an automated consumer. "
                                    "Follow the requested output format exactly. Use plain text "
                                    "without Markdown or explanations unless requested."
                                ),
                            },
                        )
                    try:
                        response = gateway.complete(messages, max_tokens=1024)
                    except GatewayError as exc:
                        usage.add(exc.usage)
                        raise
                    usage.add(response.usage_total)
                    self.store.finish(run, generation, response.text, usage.total)
                    return True
                history = self.store.history(
                    job["owner"], job["session_id"], self.mode, job["workspace_image"]
                )
                renew()
                gateway = (
                    _RunGateway(
                        self.gateway,
                        self.store,
                        run,
                        generation,
                        partial=job.get("partial_output", False),
                        usage=usage,
                    )
                    if self.gateway
                    else None
                )
                response, _, attempts = invoke(job, history, gateway, execute, renew, usage=usage)
                proposed_answer = isinstance(response, str)
                if proposed_answer and job.get("check_commands"):
                    response = self.store.pending_check(run, generation) or response
                if isinstance(response, dict):
                    self.store.request_approval(
                        run,
                        generation,
                        response,
                        APPROVAL_SECONDS,
                        usage=usage.total,
                        usage_partial=usage.partial,
                        attempts=attempts,
                        required_check=proposed_answer,
                    )
                else:
                    self.store.finish(
                        run, generation, response, usage.total, usage_partial=usage.partial
                    )
        except (LimitExceeded, RunPaused, mcp_tasks.Waiting):
            return True
        except DatabaseError:
            # A lost acknowledgement may follow a commit. Reclaim via the log.
            raise
        except Exception as exc:  # noqa: BLE001 - never log raw SDK errors or abandon a claim
            if isinstance(exc, (GatewayError, StorageError, mcp_client.Unavailable)):
                code = str(exc)
            elif isinstance(exc, ValidationError):
                code = "invalid_arguments"
            else:
                logger.error("Agent failed (%s)", type(exc).__name__)
                code = "agent_failure"
            try:
                self.store.fail(run, generation, code, usage.total, usage_partial=usage.partial)
            except StorageError as stale:
                if str(stale) != "conflict":
                    raise
                # The run is already cancelled or the lease is no longer ours.
                logger.warning("Run %s no longer held", run)
        return True

    def serve(self, stop: Event) -> None:
        while not stop.is_set():
            try:
                if not self.once():
                    stop.wait(0.5)
            except (DatabaseError, StorageError) as exc:
                logger.error("Queue unavailable (%s)", type(exc).__name__)
                stop.wait(2)
