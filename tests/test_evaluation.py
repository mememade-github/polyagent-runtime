"""Known positives and negatives for the read-only evaluator."""

import json
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from polyagent_runtime import evaluation as ev


def command():
    tree = {"a": "example"}
    args = {"argv": ["program", "a"]}
    image = "sha256:" + "e" * 64
    key = ev._digest(tree)
    digest = sha256(ev.payload(tree, args["argv"])).hexdigest()
    request = {
        "mode": "agent",
        "prompt": "Run the program.",
        "input_revision": 1,
        "workspace_image": image,
        "input_digest": key,
    }
    step = {"tool": "run_command", "args": args, "output": "ok\n"}
    call = {
        "name": "run_command",
        "args": args,
        "policy": ev.ws.POLICY,
        "id": "a",
        "version": 1,
        "workspace_sha256": key,
        "image": image,
        "input_sha256": digest,
    }
    operation = {"step": 1, "digest": "bound", "call_id": "a", "approval_id": "b"}
    result = {
        "status": "exited",
        "code": 0,
        "image": image,
        "input_sha256": digest,
        "stdout": "ok\n",
        "stdout_truncated": False,
        "stderr_truncated": False,
    }
    events = [
        ("run.queued", request),
        (
            "approval.requested",
            {"step": 1, "call": call, "id": "b", "digest": "bound", "effect": "execute"},
        ),
        ("approval.granted", {"id": "b", "digest": "bound"}),
        ("tool.started", {**operation, "input_sha256": digest}),
        ("tool.completed", {**operation, "result": {"version": 1, "command": result}}),
        ("run.succeeded", {"result": "ok"}),
    ]
    return tree, {"request": request, "steps": [step], "answer": "ok"}, events


@pytest.mark.parametrize(
    "fault,verdict",
    [
        (None, "passed"),
        ("handoff", "passed"),
        ("policy", "passed"),
        ("policy_without_receipt", "unverified_effects"),
        ("output_page", "passed"),
        ("output_page_wrong_source", "unverified_effects"),
        ("output_page_wrong_content", "unverified_effects"),
        ("wrong_handoff", "unverified_effects"),
        ("no_handoff", "unverified_effects"),
        ("cancel_before_handoff", "wrong_status"),
        ("duplicate", "unverified_effects"),
        ("reordered", "unverified_effects"),
        ("dispatch", "unverified_effects"),
        ("truncated", "unverified_effects"),
        ("changed", "wrong_proposals"),
        ("args", "wrong_proposals"),
        ("decision", "unverified_effects"),
        ("cursor", "verifier_error"),
        ("another_run", "verifier_error"),
        ("previous_turn", "reused_session"),
        ("wrong_request", "wrong_request"),
        ("unreleased", "unresolved"),
    ],
)
def test_effect_chain(fault, verdict, tmp_path, monkeypatch):
    tree, task, events = command()
    if fault and fault.startswith("output_page"):
        task["request"]["max_tool_calls"] = 2
        expected = "a" * 1200 + "PASS" + "b" * 1200
        task["steps"][0]["output"] = expected
        result = events[4][1]["result"]
        result["command"]["stdout"] = expected
        result["output_files"] = ev.ws.output_files(result["command"], 1)
        source = {
            **result["output_files"]["stdout"],
            "binding": "bound",
            "call_id": "a",
            "seq": 5,
            "version": 1,
        }
        page = {"step": 1, "offset": 1200, "length": 4, "stream": "stdout"}
        task["steps"].append({"tool": "read_output", "args": page, "output": "PASS"})
        call = {
            **events[1][1]["call"],
            "name": "read_output",
            "id": "c",
            "source": source,
            "args": page,
        }
        call.pop("input_sha256")
        if fault == "output_page_wrong_source":
            source["seq"] = 4
        read = {"version": 1, "text": "PASS", "offset": 1200, "next": 1204, "source": source}
        read["content"] = json.dumps(
            {**read, "text": "FAIL" if fault == "output_page_wrong_content" else "PASS"}
        )
        decision = {"id": "d", "digest": "read"}
        events[-1:-1] = [
            ("approval.requested", {**decision, "step": 2, "effect": "read", "call": call}),
            ("approval.granted", decision),
            (
                "tool.completed",
                {"step": 2, "call_id": "c", "approval_id": "d", "digest": "read", "result": read},
            ),
        ]
    rid = str(uuid4())
    args = SimpleNamespace(
        suite=tmp_path / "cases",
        attempts=tmp_path / "attempts",
        report=tmp_path / "results",
        port=8787,
    )
    args.suite.write_text(json.dumps([task]))
    args.attempts.write_text(
        json.dumps(
            {
                "suite_sha256": sha256(args.suite.read_bytes()).hexdigest(),
                "environment_sha256": "b" * 64,
                "runs": [rid],
            }
        )
    )
    if fault in ("policy", "policy_without_receipt"):
        if fault == "policy_without_receipt":
            assert events.pop(-2)[0] == "tool.completed"
        decision = ("policy.model", {"version": 1, "decision": "allowed"})
        events.insert(1, decision)
        events.insert(-1, decision)
    if fault in ("handoff", "wrong_handoff"):
        events[2][1]["background"] = True
        events.insert(
            -1,
            (
                "command.returned",
                {"approval_id": "b", "call_id": "a" if fault == "handoff" else "another"},
            ),
        )
    status = "succeeded"
    if fault in ("no_handoff", "cancel_before_handoff"):
        events[2][1]["background"] = True
        if fault == "cancel_before_handoff":
            events[-1] = ("run.cancelled", {})
            status = "cancelled"
    if fault == "duplicate":
        events.insert(-1, events[-2])
    elif fault == "dispatch":
        events[3][1]["input_sha256"] = "wrong"
    elif fault == "reordered":
        events[2], events[3] = events[3], events[2]
    elif fault in ("truncated", "diagnostic", "clipped"):
        events[4][1]["result"]["command"]["stdout_truncated"] = True
    elif fault == "changed":
        events[1][1]["call"]["name"] = "open_terminal"
    elif fault == "args":
        events[1][1]["call"]["args"]["argv"] = ["other"]
    elif fault == "decision":
        events[2][1]["digest"] = "displaced"
    elif fault == "wrong_request":
        events[0][1]["prompt"] += " "
    base = f"http://127.0.0.1:8787/runs/{rid}"

    def respond(request):
        assert request.method == "GET" and request.headers["authorization"] == "Bearer private"
        if str(request.url) == base:
            return httpx.Response(
                200,
                json={
                    "id": rid,
                    "session_id": "s",
                    "result": "ok" if status == "succeeded" else None,
                    "status": status,
                    "model_usage": {},
                    "guest_allocated": fault == "unreleased",
                    "unconfirmed_command": None,
                },
            )
        if str(request.url) == base + "/workspace":
            return httpx.Response(
                200,
                json={
                    "run_id": rid,
                    "session_id": "s",
                    "run_status": status,
                    "model_usage": {},
                    "image": task["request"]["workspace_image"],
                    "version": 1,
                    "digest": ev._digest(tree),
                    "files": tree,
                },
            )
        assert str(request.url) == base + "/events"
        content = ""
        for i, (kind, data) in enumerate(events, 1):
            seq = i + int(fault == "previous_turn" or (fault == "cursor" and i > 2))
            event = {
                "seq": seq,
                "id": str(uuid4()),
                "kind": kind,
                "schema_version": 1,
                "session_id": "s",
                "run_id": "other" if fault == "another_run" else rid,
                "created_at": "2026-01-01 00:00:00+00",
                "data": data,
            }
            content += f"id: {seq}\nevent: {kind}\ndata: {json.dumps(event)}\n\n"
        return httpx.Response(200, text=content)

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(**kw, transport=httpx.MockTransport(respond))
    )
    monkeypatch.setattr(httpx, "get", lambda url, **kw: get_export(url, kw))

    def get_export(url, kw):
        with client(
            transport=httpx.MockTransport(respond), trust_env=kw.pop("trust_env")
        ) as control:
            return control.get(url, **kw)

    assert ev.evaluate(args, "private") == int(verdict != "passed")
    row = json.loads(args.report.read_text().splitlines()[1])
    assert row["verdict"] == verdict
    if fault == "cancel_before_handoff":
        assert row["effects_match"] and row["answer_match"] is None
    if fault == "args":
        assert row["choices"] == {
            "proposed": 1,
            "expected": 1,
            "tools_matched": 1,
            "arguments_matched": 0,
        }


@pytest.mark.parametrize(
    "fault",
    [
        "ok",
        "receipt",
        "reference",
        "screen",
        "hidden",
        "diagnostic",
        "clipped",
        "truncated",
        "old",
        "dialog",
        "changed",
        "mismatch",
    ],
)
def test_browser_postcondition_and_reference(fault):
    import base64
    from copy import deepcopy

    files = {"site.html": "<button id='go' type='button'>Go</button>"}
    req = {
        "workspace_image": "sha256:" + "a" * 64,
        "mode": "agent",
        "browser": True,
        "browser_interactions": True,
        "input_revision": 1,
        "input_digest": ev._digest(files),
        "max_tool_calls": 2,
        "prompt": "check",
    }
    nav = {
        "files": ["site.html"],
        "tabs": ["site.html"],
        "tab": 0,
        "frame": "",
        "visit": "",
        "back": False,
    }
    act = {"target": "go", "verb": "click", "expected": "Saved", "confirm": "", "value": ""}
    steps = [
        ev.Step(tool="workspace_browser", args=nav, output="Ready"),
        ev.Step(tool="workspace_interact", args=act, output="Saved"),
    ]
    ev.Task(request=req, steps=steps, answer="yes").validate_plan()
    rows = []
    previous = None
    for index, step in enumerate(steps, 1):
        args = step.args if index == 1 else {**step.args, "reference": "call1"}
        job = nav if index == 1 else ev.ws.interaction(*previous, args)
        digest = sha256(ev.payload(files, None, browser=job)).hexdigest()
        call = {
            "id": "call" + str(index),
            "args": args,
            "name": step.tool,
            "version": 1,
            "policy": ev.ws.POLICY,
            "image": req["workspace_image"],
            "workspace_sha256": req["input_digest"],
            "input_sha256": digest,
        }
        if index == 2:
            call["browser"] = job
        meta = {"id": "proposal" + str(index), "digest": "digest" + str(index)}
        detail = {
            "version": "160.0.8195.19",
            "tabs": nav["tabs"],
            "frames": nav["tabs"],
            "aria": step.output,
            "requests": [],
            "messages": [],
            "blocked": 0,
            "truncated": False,
            "controls": [{"id": "go", "bounds": [1, 2, 3, 4], "type": "button"}],
            "document": "a" * 64,
            "jpeg": base64.b64encode(b"\xff\xd8\xff" + b"fixture" + b"\xff\xd9").decode(),
        }
        if index == 2:
            detail.update(effect="matched", dialog="none")
        command = ev.ws.browser_receipt(
            {
                "status": "observed",
                "input_sha256": digest,
                "image": call["image"],
                "observation": detail,
            },
            job,
            call["id"],
        )
        visible = {k: v for k, v in command.items() if k != "screen"}
        if index == 1:
            previous = call, command
        operation = {
            "step": index,
            "approval_id": meta["id"],
            "digest": meta["digest"],
            "call_id": call["id"],
        }
        result = {
            "version": 1,
            "command": command,
            "content": json.dumps({"version": 1, "command": visible}),
        }
        for kind, record in [
            (
                "approval.requested",
                {
                    **meta,
                    "step": index,
                    "call": call,
                    "effect": "browse" if index == 1 else "interact",
                },
            ),
            ("approval.granted", meta),
            ("tool.started", {**operation, "input_sha256": digest}),
            ("tool.completed", {**operation, "result": result}),
        ]:
            rows.append({"kind": kind, "data": deepcopy(record)})
    action = rows[4]["data"]["call"]
    end = rows[-1]["data"]["result"]
    if fault == "receipt":
        rows[-1]["data"]["digest"] = "other"
    if fault == "reference":
        action["args"]["reference"] = "other"
    if fault == "screen":
        end["command"]["screen_sha256"] = "1" * 64
    if fault == "hidden":
        end["content"] = json.dumps({"command": end["command"], "version": 1})
    if fault in ("truncated", "diagnostic", "clipped"):
        end["command"]["observation"]["truncated"] = True
    if fault in ("diagnostic", "clipped"):
        end["command"]["observation"]["aria_truncated"] = fault == "clipped"
    if fault == "old":
        action["browser"]["action"]["document"] = "2" * 64
    if fault == "dialog":
        end["command"]["observation"]["dialog"] = "dismissed"
    if fault == "changed":
        end["command"]["observation"]["effect"] = "unverified"
    if fault == "mismatch":
        steps[1].output = "Other"
    if fault in ("changed", "truncated", "dialog", "clipped", "diagnostic"):
        end["content"] = json.dumps(
            {"version": 1, "command": {k: v for k, v in end["command"].items() if k != "screen"}}
        )

    def compare():
        ev._require(ev._choices(rows, steps)["arguments_matched"] == 2)
        stream = iter(rows)
        seen = set()
        before = ev._step(stream, 1, steps[0], req, files, seen, "run.succeeded", None)
        ev._step(stream, 2, steps[1], req, files, seen, "run.succeeded", before)
        assert next(stream, None) is None

    if fault in ("ok", "diagnostic"):
        compare()
    else:
        with pytest.raises(ValueError):
            compare()
