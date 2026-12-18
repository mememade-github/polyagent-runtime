"""Compare a fixed population of tasks to owner-visible evidence, without dispatch."""

import json
import os
import sys
from collections import Counter
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import UUID

import httpx
from pydantic import Field

from . import mcp_calls, mcp_client, mcp_tasks
from . import workspace as ws
from .api import unique_fields
from .executor import ExecutionError, payload
from .grading import _emit, _resolve
from .harness import POLICY, Read
from .storage import MAX_TOOL_CALLS, QUESTION_POLICY, Question, _digest


class ExpectedFailure(ws.Arguments):
    code: int = Field(ge=1, le=255)
    stderr: str = Field(min_length=1)


class Step(ws.Arguments):
    tool: Literal[
        "ask_user",
        "mcp_request",
        "read_document",
        "workspace_list",
        "workspace_read",
        "workspace_patch",
        "read_output",
        "run_command",
        "workspace_browser",
        "workspace_interact",
    ]
    args: dict
    output: str | None
    expected_failure: ExpectedFailure | None = None
    expected_artifact_sha256: str | None = Field(default=None, pattern="^[0-9a-f]{64}$")
    interaction: dict | None = None


class Task(ws.Arguments):
    request: dict
    steps: list[Step] = Field(max_length=MAX_TOOL_CALLS)
    answer: str | None
    require_receipt: bool = False

    def validate_plan(self):
        if self.require_receipt:
            recipient = self.request.get("recipient")
            _require(isinstance(recipient, str) and recipient.strip())
        _require(
            self.request.get("mode") in ("local", "demo", "agent") and self.request.get("prompt")
        )
        _require(len(self.steps) <= self.request.get("max_tool_calls", 1))
        for i, step in enumerate(self.steps):
            if step.expected_artifact_sha256 is not None:
                _require(step.tool == "run_command" and step.output and not step.expected_failure)
                argv = ws.Command.model_validate(step.args).argv
                _require(
                    argv[0] == "python-build" or (argv[0] == "python-export" and len(argv) >= 3)
                )
            if step.expected_failure:
                _require(step.tool == "run_command" and step.output is not None)
            if step.interaction is not None:
                _require(
                    step.tool == mcp_calls.NAME
                    and step.output is not None
                    and self.request.get("allow_questions")
                )
            if step.tool == "ask_user":
                _require(self.request.get("allow_questions") is True)
                _require(step.args == {} and step.output is not None)
            elif step.tool == mcp_calls.NAME:
                _require(
                    self.request.get("mode") == "agent"
                    and self.request.get("mcp")
                    and self.request.get("mcp_policy")
                )
                mcp_calls.Request.model_validate(step.args).arguments()
                if step.output is not None:
                    json.loads(step.output, object_pairs_hook=unique_fields)
            elif step.tool == "read_document":
                Read.model_validate(step.args)
            else:
                if step.tool in ("workspace_browser", "workspace_interact"):
                    _require(
                        self.request.get("browser") is True and self.request["mode"] == "agent"
                    )
                    _require(step.output is None or bool(step.output.strip()))
                if step.tool == "workspace_interact":
                    _require(
                        i > 0
                        and self.steps[i - 1].tool == "workspace_browser"
                        and self.request.get("browser_interactions") is True
                        and "reference" not in step.args
                        and step.args.get("verb") != "prepare"
                    )
                    ws.Interact.model_validate({**step.args, "reference": "previous"})
                else:
                    ws.TOOLS[step.tool].model_validate(step.args)
                if step.tool == "workspace_list" and step.output is not None:
                    page = json.loads(step.output, object_pairs_hook=unique_fields)
                    _require(isinstance(page, dict) and page.keys() == {"matches", "next"})
                    _require(isinstance(page["matches"], list))
                if step.tool == "workspace_patch":
                    _require(not self.request.get("patch_hook"))
                    if step.output is not None:
                        _require(
                            len(step.output) == 64
                            and bytes.fromhex(step.output).hex() == step.output
                        )
                if step.tool == "read_output":
                    source = step.args["step"]
                    _require(source <= i and self.steps[source - 1].tool == "run_command")
                _require("workspace_image" in self.request)
            if step.output is None:
                _require(i == len(self.steps) - 1)
        _require((self.answer is None) == bool(self.steps and self.steps[-1].output is None))


class Attempts(ws.Arguments):
    suite_sha256: str
    environment_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    runs: list[str | None] = Field(max_length=256)


def _require(condition):
    if not condition:
        raise ValueError("Invalid evidence or plan")


def _load(path):
    with open(path, "rb") as file:
        raw = file.read(1048577)
    _require(len(raw) <= 1048576)
    return json.loads(raw.decode(), object_pairs_hook=unique_fields), sha256(raw).hexdigest()


def _history(client, run):
    response = client.get(f"/runs/{run['id']}/events").raise_for_status()
    events = []
    ids = set()
    for block in response.text.removesuffix("\n\n").split("\n\n"):
        cursor, kind, line = block.split("\n")
        _require(line.startswith("data: "))
        event = json.loads(line[6:], object_pairs_hook=unique_fields)
        _require(
            cursor == f"id: {event['seq']}"
            and kind == f"event: {event['kind']}"
            and (not events or event["seq"] == events[-1]["seq"] + 1)
            and event["run_id"] == run["id"]
            and event["session_id"] == run["session_id"]
            and event["schema_version"] == 1
            and event["id"] not in ids
        )
        ids.add(event["id"])
        events.append(event)
    return events


def _take(stream, kind):
    event = next(stream)
    _require(event["kind"] == kind)
    return event["data"]


def _choices(events, steps):
    proposals = [
        event["data"]
        for event in events
        if event["kind"] in ("approval.requested", "input.requested")
    ]
    required = [i for i, p in enumerate(proposals, 1) if p.get("origin") == "required_check"]
    names = arguments = different_edits = 0
    for index, (proposal, step) in enumerate(zip(proposals, steps)):
        call = proposal["call"]
        if step.tool == call["name"]:
            names += 1
            if step.tool == "ask_user":
                Question.model_validate(call["args"])
                arguments += 1
            else:
                actual = (
                    {"path": call["path"], "version": call["version"]}
                    if step.tool == "read_document"
                    else call["args"]
                )
                expected = step.args
                if step.tool == "workspace_interact":
                    expected = {**expected, "reference": proposals[index - 1]["call"]["id"]}
                if _digest(actual) == _digest(expected):
                    arguments += 1
                elif step.tool == "workspace_patch" and step.output is not None:
                    different_edits += 1
    return {
        "expected": len(steps),
        "proposed": len(proposals),
        "tools_matched": names,
        "arguments_matched": arguments,
        **({"runtime_checks": required} if required else {}),
        **({"different_edits": different_edits} if different_edits else {}),
    }


def _browser_output(call, result, step, navigation, previous):
    command = result["command"]
    _require(command["image"] == call["image"] and command["input_sha256"] == call["input_sha256"])
    _require(command["status"] == "observed" and "jpeg" not in command["observation"])
    raw = {**command, "observation": {**command["observation"], "jpeg": command["screen"]}}
    rebuilt = ws.browser_receipt(raw, navigation, call["id"])
    _require(_digest(rebuilt) == _digest(command))
    visible = {key: value for key, value in command.items() if key != "screen"}
    content = json.loads(result["content"], object_pairs_hook=unique_fields)
    _require(_digest(content) == _digest({"version": call["version"], "command": visible}))
    obs = command["observation"]
    # Legacy receipts do not distinguish a clipped diagnostic from a clipped snapshot.
    _require(not obs.get("aria_truncated", obs["truncated"]) and obs["aria"] == step.output)
    if step.tool == "workspace_interact":
        _require(
            obs.get("effect") == "matched"
            and step.args["expected"] not in previous[1]["observation"]["aria"]
            and step.args["expected"] in obs["aria"]
        )


def _page(events, step):
    """Rebuild the expected read from a command checked earlier in this sequence."""
    args = step.args
    (event,) = (
        e for e in events if e["kind"] == "tool.completed" and e["data"]["step"] == args["step"]
    )
    receipt = event["data"]
    result = receipt["result"]
    command = result["command"]
    key = args["stream"]
    files = ws.output_files(command, args["step"])
    _require(key in files and _digest(files) == _digest(result["output_files"]))
    source = {
        **files[key],
        "seq": event["seq"],
        "call_id": receipt["call_id"],
        "version": result["version"],
        "binding": receipt["digest"],
    }
    start = args["offset"]
    text = command[key]
    _require(start < len(text))
    stop = start + args["length"]
    return {
        "source": source,
        "offset": start,
        "next": stop if stop < len(text) else None,
        "text": text[start:stop],
    }


def _response(stream, event, prompt, call, request, step, state):
    item = {k: v for k, v in prompt.items() if k != "prompt_digest"}
    digest = _digest([event["run_id"], event["session_id"], item])
    _require(
        prompt["prompt_digest"] == digest
        and prompt["untrusted"] is True
        and prompt["server_name"]
        and item["server"] == call["server"]
        and item["destination"] == call["destination"]
        and item["tool"] == call["args"]["name"]
        and item["taskId"] == state["taskId"]
        and state["status"] == "input_required"
    )
    sampling = item["params"]["mode"] == "sampling"
    if sampling:
        _require(
            request.get("mcp_sampling") == item["tool"]
            and item["params"] == {"mode": "sampling", **call["sampling"]}
            and step.interaction.get("sample")
        )
    elif item["params"]["mode"] == "roots":
        selected = mcp_client.Roots.model_validate(request.get("mcp_roots"))
        _require(
            request.get("workspace_image")
            and selected.tool == item["tool"]
            and selected.uris() == item["params"]["roots"] == call["roots"]
            and call["workspace"]
            == {"version": request["input_revision"], "digest": request["input_digest"]}
        )
    else:
        _require(call.get("elicitation"))
    answer = _take(stream, "mcp.answer")
    decision = _take(stream, "mcp.decision")
    response = answer["response"]
    binding = _digest([prompt, answer["by"], response])
    _require(
        answer["call_id"] == call["id"] == decision["call_id"]
        and answer["by"] == request["recipient"] != decision["by"]
        and binding == answer["answer_digest"] == decision["digest"]
        and decision["approve"] is True
        and response
        == mcp_tasks.response(item, response.get("action", "accept"), response.get("content"))
        and step.interaction
        == {
            "key": item["key"],
            "params": item["params"],
            "response": response,
            **({"sample": step.interaction["sample"]} if sampling else {}),
        }
    )
    return {"call_id": call["id"], "answer_digest": binding}


def _sample(event, events, call, answer, exposure):
    data = event["data"]
    spec = call["sampling"]
    text = spec["messages"][0]["content"]["text"]
    seq = event["seq"] - 1
    policy = next(e for e in events if e["seq"] == seq)
    route = policy["data"]
    _require(
        data
        == {
            **answer,
            "policy_seq": seq,
            "messages": _digest([{"role": "user", "content": text}]),
            "max_tokens": spec["maxTokens"],
        }
        and policy["kind"] == "policy.model"
        and policy["generation"] == event["generation"]
        and route["tools"] == []
        and all(
            route[k] == exposure[k]
            for k in ("version", "decision", "subject", "target", "deployment")
        )
    )
    return data


def _step(stream, index, step, request, files, seen, terminal, previous, events=()):
    question = step.tool == "ask_user"
    proposal = _take(stream, "input.requested" if question else "approval.requested")
    call = proposal["call"]
    ref = proposal["id"], proposal["digest"]
    _require(proposal["step"] == index and call["name"] == step.tool)
    for field, value in zip(("approval", "digest", "call"), (*ref, call["id"]), strict=True):
        _require(value and (field, value) not in seen)
        seen.add((field, value))
    if question:
        _require(call["policy"] == QUESTION_POLICY and proposal["effect"] == "input")
    elif step.tool == mcp_calls.NAME:
        remote = mcp_calls.Request.model_validate(step.args)
        _require(
            call["policy"] == mcp_calls.POLICY
            and call["server"] == request["mcp"]
            and call["version"] == request["mcp_policy"] == proposal["authority"]["version"]
            and proposal["authority"]["subject"] == request["recipient"]
            and proposal["effect"] == ("remote_call" if remote.kind == "tools" else "remote_read")
            and _digest(remote.arguments()) == _digest(call["arguments"])
        )
        exposure = None
        for event in events:
            if event["kind"] == "policy.model":
                exposure = event["data"]
            if event["kind"] == "approval.requested" and event["data"]["id"] == proposal["id"]:
                break
        _require(
            exposure
            and exposure["decision"] == "allowed"
            and mcp_calls.NAME in exposure["tools"]
            and exposure["version"] == call["version"]
            and exposure["mcp"]["alias"] == call["server"]
            and exposure["mcp"]["identity"] == call["identity"]
            and {"kind": remote.kind, "name": remote.name, "sha256": call["definition_sha256"]}
            in exposure["mcp"]["definitions"]
        )
    elif step.tool == "read_document":
        _require(call["policy"] == POLICY and proposal["effect"] == "read")
    else:
        _require(
            call["policy"] == ws.POLICY
            and proposal["effect"]
            == {
                "run_command": "execute",
                "workspace_patch": "edit",
                "workspace_browser": "browse",
                "workspace_interact": "interact",
            }.get(step.tool, "read")
            and call["image"] == request["workspace_image"]
            and call["version"] == request["input_revision"]
            and call["workspace_sha256"] == request["input_digest"]
        )
        if step.tool == "run_command":
            digest = sha256(payload(files, step.args["argv"])).hexdigest()
            _require(call["input_sha256"] == digest)
        elif step.tool == "workspace_patch":
            ws.Patch.model_validate(call["args"])
            aligned = "applied_changes" in call
            updated, diff, applied = ws.prepare_patch(files, call["args"]["changes"], align=aligned)
            if aligned:
                _require(applied == call["applied_changes"] and applied != call["args"]["changes"])
            if call["args"] != step.args:
                expected, _, _ = ws.prepare_patch(files, step.args["changes"], align=aligned)
                _require(expected == updated)
            _require(
                "hook" not in call
                and call["changes"] == diff
                and call["next_sha256"] == _digest(updated)
            )
        elif step.tool == "read_output":
            page = _page(events, step)
            _require(_digest(call.get("source")) == _digest(page["source"]))
        elif step.tool in ("workspace_browser", "workspace_interact"):
            navigation = step.args
            if step.tool == "workspace_interact":
                _require(previous and previous[0]["name"] == "workspace_browser")
                navigation = ws.interaction(previous[0], previous[1], call["args"])
                _require(_digest(navigation) == _digest(call["browser"]))
            selected = ws.browser_files(files, navigation)
            digest = sha256(payload(selected, None, browser=navigation)).hexdigest()
            _require(call["input_sha256"] == digest)
    rejected = step.output is None
    decision = _take(
        stream,
        "input.answered" if question else "approval.rejected" if rejected else "approval.granted",
    )
    _require((decision["id"], decision["digest"]) == ref)
    background = decision.get("background", False)
    _require(
        type(background) is bool
        and (not background or (not rejected and step.tool == "run_command"))
    )
    if rejected:
        return
    if question:
        _require(decision["by"] == request["recipient"] and decision["text"] == step.output)

    def receipt(kind, event=None):
        if event is None:
            event = next(stream)
        _require(event["kind"] == kind)
        data = event["data"]
        _require(
            (data["approval_id"], data["digest"]) == ref
            and data["step"] == index
            and data["call_id"] == call["id"]
        )
        return data

    if step.tool in ("run_command", "workspace_browser", "workspace_interact"):
        _require(receipt("tool.started")["input_sha256"] == digest)
    elif step.tool == mcp_calls.NAME:
        _require(decision["by"] != request["recipient"])
        receipt("tool.started")
    event = next(stream)
    prior = answer = sampling = None
    released = False
    sent = needs_input = False
    if step.tool == mcp_calls.NAME and event["kind"] == "mcp.created":
        _require(call.get("tasks") is True and remote.kind == "tools")
        while True:
            record = receipt("mcp.progress" if prior else "mcp.created", event)
            state = record.get("task")
            mcp_tasks.verify(state, prior)
            if state["status"] == "input_required":
                _require(
                    (call.get("elicitation") is True or call.get("roots") or call.get("sampling"))
                    and request.get("allow_questions")
                    and step.interaction
                )
                needs_input = True
            else:
                _require(state["status"] in ("working", "completed") and (not needs_input or sent))
            stamp = datetime.fromisoformat(event["created_at"])
            _require(stamp.tzinfo and stamp < datetime.fromisoformat(proposal["expires_at"]))
            mcp_tasks.check(state, stamp)
            _require(record.get("server_task") == _digest([call["destination"], state["taskId"]]))
            if prior:
                mcp_tasks.check(prior, stamp)
                _require(
                    state["status"] in ("working", "input_required")
                    or record.get("interrupted") is True
                    and state == prior
                )
            prior = state
            event = next(stream)
            if event["kind"] == "mcp.prompt":
                _require(answer is None)
                answer = _response(
                    stream, event, receipt("mcp.prompt", event), call, request, step, state
                )
                event = next(stream)
            if event["kind"] == "mcp.sampling":
                _require(answer and not sampling and step.interaction.get("sample"))
                sampling = _sample(event, events, call, answer, exposure)
                event = next(stream)
                _require(event["kind"] == "mcp.progress")
            if event["kind"] == "mcp.sample":
                _require(sampling and not released and state["status"] == "input_required")
                output = event["data"]
                release = _take(stream, "mcp.release")
                digest = _digest([answer["answer_digest"], sampling, output["response"]])
                _require(
                    output["call_id"] == call["id"] == release["call_id"]
                    and release["approve"] is True
                    and release["by"] != request["recipient"]
                    and digest == output["output_digest"] == release["digest"]
                    and output["response"] == step.interaction["sample"]
                )
                released = True
                answer = {"call_id": call["id"], "answer_digest": digest}
                event = next(stream)
            if event["kind"] == "mcp.sending":
                _require(
                    answer
                    and released == ("sample" in step.interaction)
                    and not sent
                    and event["data"] == answer
                    and _take(stream, "mcp.sent") == answer
                )
                sent = True
                event = next(stream)
            if event["kind"] != "mcp.progress":
                break
    _require(needs_input == sent == (step.interaction is not None))
    result = receipt("tool.completed", event)["result"]
    if prior:
        final = result.get("remote_task")
        mcp_tasks.verify(final, prior)
        stamp = datetime.fromisoformat(event["created_at"])
        _require(stamp.tzinfo and stamp < datetime.fromisoformat(proposal["expires_at"]))
        mcp_tasks.check(prior, stamp)
        mcp_tasks.check(final, stamp)
        _require(final["status"] == "completed" and final["taskId"] not in result["content"])
    else:
        _require("remote_task" not in result)
    if background:
        # Cancellation or failure can win after a confirmed effect but before handoff.
        handoff = next(stream, None)
        if handoff is None:
            _require(terminal in ("run.failed", "run.cancelled"))
        else:
            _require(
                handoff["kind"] == "command.returned"
                and handoff["data"] == {"approval_id": ref[0], "call_id": call["id"]}
            )
    _require(result["version"] == call["version"])
    if step.tool == "run_command":
        command = result["command"]
        _require(command["image"] == call["image"] and command["input_sha256"] == digest)
        if failure := step.expected_failure:
            _require(
                command["status"] == "exited"
                and type(command["code"]) is int
                and command["code"] == failure.code
                and not command.get("output_withheld")
                and command["stdout_truncated"] is False
                and command["stderr_truncated"] is False
                and command["stdout"] == step.output
                and command["stderr"] == failure.stderr
            )
        else:
            _require(ws.assess(sha256(step.output.encode()).hexdigest(), command) == "passed")
            if step.expected_artifact_sha256 is not None:
                artifact = command.get("artifact")
                argv = step.args["argv"]
                export = argv[0] == "python-export"
                _require(
                    isinstance(artifact, dict)
                    and artifact.get("sha256") == step.expected_artifact_sha256
                    and type(artifact.get("bytes")) is int
                    and artifact["bytes"] > 0
                    and (not export or artifact.get("name") == argv[1])
                )
    elif step.tool == "workspace_patch":
        published = {"version": call["version"] + 1, "digest": step.output}
        expected = {"version": call["version"], "published": published}
        _require(
            step.output == call["next_sha256"]
            and result["published"] == published
            and json.loads(result["content"], object_pairs_hook=unique_fields) == expected
        )
        return updated
    elif step.tool in ("workspace_browser", "workspace_interact"):
        _browser_output(call, result, step, navigation, previous)
        return call, result["command"]
    elif step.tool in ("workspace_list", "workspace_read", "read_output"):
        if step.tool != "read_output":
            page = ws.observe(files, step.tool, step.args)
        if step.tool == "workspace_list":
            _require(
                _digest(json.loads(step.output, object_pairs_hook=unique_fields)) == _digest(page)
            )
        else:
            _require(page["text"] == step.output)
        expected = {**page, "version": call["version"]}
        _require(
            _digest({k: v for k, v in result.items() if k != "content"}) == _digest(expected)
            and _digest(json.loads(result["content"], object_pairs_hook=unique_fields))
            == _digest(expected)
        )
    elif step.tool == mcp_calls.NAME:
        data = json.loads(step.output, object_pairs_hook=unique_fields)
        expected = {"untrusted": True, "kind": remote.kind, "name": remote.name, "data": data}
        _require(
            _digest(result["data"]) == _digest(data)
            and _digest(json.loads(result["content"], object_pairs_hook=unique_fields))
            == _digest(expected)
        )
    else:
        _require(result["content"] == step.output)


def _effects(events):
    """Check local checkpoint and resume pairs around an approved MCP task."""
    approval = pending = paused = None
    waiting = False
    tags = set()
    for event in events:
        kind, data = event["kind"], event["data"]
        if paused:
            _require(kind == "run.resumed" and data == {"id": pending, "cursor": paused})
            paused = pending = None
        elif kind == "pause.requested" and approval:
            tag = data.get("id")
            _require(not pending and isinstance(tag, str) and tag and tag not in tags)
            pending = tag
            tags.add(tag)
        elif kind == "run.paused" and pending:
            _require(
                data.get("id") == pending
                and data.get("approval_id") == approval
                and data.get("return_to") == ("awaiting_approval" if waiting else "queued")
                and data.get("generation") == event["generation"]
            )
            paused = event["seq"]
        elif kind not in {"run.claimed", "policy.model", "model.overload"}:
            if kind in ("approval.requested", "mcp.prompt", "mcp.sample"):
                waiting = True
            if kind in ("approval.granted", "mcp.decision", "mcp.release"):
                waiting = False
            if kind == "approval.requested":
                _require(not pending)
                call = data["call"]
                approval = (
                    data["id"] if call["name"] == mcp_calls.NAME and call.get("tasks") else None
                )
            yield event
    _require(not pending)


def _revision(client, session, version, digest):
    _require(type(version) is int and version > 0)
    snapshot = (
        client.get(f"/sessions/{UUID(session)}/workspace", params={"version": version})
        .raise_for_status()
        .json()
    )
    _require(
        snapshot["version"] == version
        and snapshot["digest"] == digest == _digest(snapshot["files"])
    )
    ws.validate(snapshot["files"])
    return snapshot["files"]


def _compare(client, port, token, row, task):
    rid = row["run_id"]
    run = client.get(f"/runs/{rid}").raise_for_status().json()
    _require(run["id"] == rid)
    status = run["status"]
    row.update(status=status, model_usage=run["model_usage"])
    if status not in ("succeeded", "failed", "cancelled"):
        return "unfinished"
    events = _history(client, run)
    if events[0]["seq"] != 1:
        return "reused_session"
    start, end = (datetime.fromisoformat(e["created_at"]) for e in (events[0], events[-1]))
    row.update(
        elapsed_ms=round(1000 * (end - start).total_seconds()), events_sha256=_digest(events)
    )
    row["request_match"] = events[0]["kind"] == "run.queued" and _digest(
        events[0]["data"]
    ) == _digest(task.request)
    terminal = events[-1]
    _require(
        terminal["kind"]
        in {
            "succeeded": ("run.succeeded",),
            "failed": ("run.failed",),
            "cancelled": ("run.cancelled", "approval.expired", "approval.rejected"),
        }[status]
    )
    expected = "succeeded" if task.answer is not None else "cancelled"
    row["status_match"] = status == expected
    row["answer_match"] = None
    if terminal["kind"] == "run.succeeded":
        _require(isinstance(run["result"], str) and run["result"] == terminal["data"]["result"])
        if task.answer is not None:
            row["answer_match"] = run["result"] == task.answer
    if task.require_receipt:
        # The receipt is read separately from the immutable event stream.
        # Preserve both observations even if the answer or effects are wrong.
        delivery = run.get("delivery")
        receipt = delivery.get("receipt") if isinstance(delivery, dict) else None
        row["delivery_sha256"] = _digest(delivery)
        row["receipt_match"] = (
            isinstance(receipt, dict)
            and delivery.get("recipient") == task.request["recipient"]
            and events[0]["data"].get("recipient") == task.request["recipient"]
            and isinstance(terminal["id"], str)
            and bool(terminal["id"])
            and receipt.get("event_id") == terminal["id"]
        )
    row["choices"] = _choices(events, task.steps)
    row["effects_match"] = None
    if run["guest_allocated"] or run["unconfirmed_command"]:
        return "unresolved"
    different_edits = row["choices"].get("different_edits", 0)
    if row["choices"]["arguments_matched"] + different_edits != len(task.steps) or row["choices"][
        "proposed"
    ] != len(task.steps):
        row["effects_match"] = False
        return "wrong_proposals"
    files = target = None
    current = task.request
    edits = any(step.tool == "workspace_patch" for step in task.steps)
    if "workspace_image" in current:
        target = _resolve(rid, port, token)
        _require(target["session_id"] == run["session_id"] and target["run_status"] == status)
        _require(target["image"] == current["workspace_image"])
        if edits:
            files = _revision(
                client, run["session_id"], current["input_revision"], current["input_digest"]
            )
        else:
            _require(
                target["digest"] == current["input_digest"]
                and target["version"] == current["input_revision"]
            )
            files = target["files"]
    # Rejection is itself a decision. Other terminal events may follow
    # a complete sequence of effects, even if the final model response failed.
    end_index = len(events) if terminal["kind"] == "approval.rejected" else len(events) - 1
    # Keep decisions in the evidence digest. They cannot substitute for a
    # proposal, approval, dispatch or receipt in the ordered effect chain.
    stream = _effects(events[1:end_index])
    seen = set()
    try:
        previous = None
        for index, step in enumerate(task.steps, 1):
            previous = _step(
                stream, index, step, current, files, seen, terminal["kind"], previous, events
            )
            if step.tool == "workspace_patch" and step.output is not None:
                current = {
                    **current,
                    "input_revision": current["input_revision"] + 1,
                    "input_digest": step.output,
                }
                files = _revision(client, run["session_id"], current["input_revision"], step.output)
                _require(files == previous)
                previous = None
        _require(next(stream, None) is None)
        if edits:
            _require(
                target["version"] == current["input_revision"]
                and target["digest"] == current["input_digest"]
                and target["files"] == files
            )
        _require(task.answer is not None or terminal["kind"] == "approval.rejected")
    except (StopIteration, ValueError):
        row["effects_match"] = False
        return "unverified_effects"
    row["effects_match"] = True
    if not row["request_match"]:
        return "wrong_request"
    if not row["status_match"]:
        return "wrong_status"
    if row["answer_match"] is False:
        return "wrong_answer"
    if row.get("receipt_match") is False:
        return "unverified_delivery"
    return "equivalent_edit" if different_edits else "passed"


def evaluate(args, token):
    suite, digest = _load(args.suite)
    raw, attempts = _load(args.attempts)
    bindings = Attempts.model_validate(raw)
    _require(isinstance(suite, list) and 0 < len(suite) <= 256 and digest == bindings.suite_sha256)
    _require(0 < args.port <= 65535)
    counts = Counter(bindings.runs)
    total = max(len(suite), len(bindings.runs))
    passed = 0
    code = [
        Path(__file__).with_name(f"{name}.py").read_text()
        for name in (
            "evaluation",
            "grading",
            "workspace",
            "executor",
            "storage",
            "harness",
            "api",
            "mcp_calls",
            "mcp_client",
            "mcp_tasks",
        )
    ]
    fd = os.open(args.report, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with (
        os.fdopen(fd, "w") as handle,
        httpx.Client(
            base_url=f"http://127.0.0.1:{args.port}",
            trust_env=False,
            follow_redirects=False,
            headers={"Authorization": "Bearer " + token},
            timeout=10,
        ) as client,
    ):
        _emit(
            handle,
            {
                "event": "start",
                "suite_sha256": digest,
                "attempts_sha256": attempts,
                "declared_environment_sha256": bindings.environment_sha256,
                "verifier_sha256": _digest([code, sys.version]),
                "planned": len(suite),
                "total": total,
            },
        )
        for i in range(total):
            row = {"event": "result", "case": i}
            rid = bindings.runs[i] if i < len(bindings.runs) else None
            verdict = "collection_error"
            try:
                if i >= len(suite):
                    verdict = "unexpected_attempt"
                else:
                    task = Task.model_validate(suite[i])
                    task.validate_plan()
                    if rid is None:
                        verdict = "missing"
                    elif str(UUID(rid)) == rid:
                        row["run_id"] = rid
                        verdict = (
                            "duplicate"
                            if counts[rid] > 1
                            else _compare(client, args.port, token, row, task)
                        )
            except httpx.HTTPError:
                verdict = "unavailable"
            except (
                KeyError,
                IndexError,
                AttributeError,
                TypeError,
                ValueError,
                OverflowError,
                ExecutionError,
                RecursionError,
            ):
                if "run_id" in row:
                    verdict = "verifier_error"
            passed += verdict == "passed"
            _emit(handle, {**row, "verdict": verdict})
        _emit(handle, {"event": "summary", "total": total, "passed": passed})
    return 0 if total == passed else 1
