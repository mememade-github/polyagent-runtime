"""Known positives and negatives for the read-only evaluator."""

import json
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from polyagent_runtime import evaluation as ev


def command(content="example"):
    tree = {"a": content}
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


def repair(tree, task, events, fault):
    task["request"]["max_tool_calls"] = 3
    failure = {"code": 1, "stderr": "assertion failed\n"}
    original = task["steps"][0]
    task["steps"][0] = {**original, "output": "", "expected_failure": failure}
    before = events[4][1]["result"]["command"]
    before.update(**failure, stdout="")
    if fault == "patch_wrong_failure":
        before["stderr"] = "missing file\n"
    if fault == "patch_clipped":
        before["stderr_truncated"] = True
    args = {"changes": [{"kind": "replace", "path": "a", "before": "example", "after": "fixed"}]}
    if fault in ("patch_crlf", "patch_wrong_endings"):
        args["changes"][0].update(before="example\n", after="fixed\n")
        new, diff, applied = ev.ws.prepare_patch(tree, args["changes"])
    else:
        new, diff = ev.ws.preview(tree, args["changes"])
    key = ev._digest(new)
    edit = {
        **events[1][1]["call"],
        "id": "p",
        "name": "workspace_patch",
        "args": args,
        "changes": diff,
        "next_sha256": key,
    }
    edit.pop("input_sha256")
    if fault in ("patch_crlf", "patch_wrong_endings"):
        edit["applied_changes"] = applied if fault == "patch_crlf" else args["changes"]
    if fault in ("patch_equivalent", "patch_different"):
        replacement = "fix" if fault == "patch_different" else "fixed"
        change = {**args["changes"][0], "after": replacement}
        edit["args"] = {
            "changes": [
                {**change, "after": "transition"},
                {**change, "before": "transition"},
            ]
        }
    if fault == "patch_diff":
        edit["changes"] = {}
    grant = {"id": "g", "digest": "patch"}
    events.pop()
    events.append(("approval.requested", {**grant, "step": 2, "effect": "edit", "call": edit}))
    deny = fault.startswith("patch_deny")
    task["steps"].append({"tool": "workspace_patch", "args": args, "output": None if deny else key})
    if deny:
        task["answer"] = None
        events.append(("approval.rejected", grant))
        return {1: tree}, 1 if fault == "patch_deny" else 2
    published = {"version": 2, "digest": key}
    result = {"version": 1, "published": published}
    result["content"] = json.dumps(result)
    if fault == "patch_receipt":
        published["version"] = 3
    events.extend(
        [
            ("approval.granted", grant),
            (
                "tool.completed",
                {
                    "step": 2,
                    "call_id": "p",
                    "approval_id": "g",
                    "digest": "patch",
                    "result": result,
                },
            ),
        ]
    )
    task["steps"].append(original)
    _, _, retry = command()
    digest = sha256(ev.payload(new, original["args"]["argv"])).hexdigest()
    if fault == "patch_stale":
        digest = before["input_sha256"]
    retry[1][1].update(step=3, id="r", digest="retry")
    retry[1][1]["call"].update(id="c", version=2, workspace_sha256=key, input_sha256=digest)
    retry[2][1].update(id="r", digest="retry")
    for _, data in retry[3:5]:
        data.update(step=3, call_id="c", approval_id="r", digest="retry")
    retry[3][1]["input_sha256"] = digest
    retry[4][1]["result"].update(version=2)
    retry[4][1]["result"]["command"]["input_sha256"] = digest
    events.extend(retry[1:])
    return {1: tree, 2: new}, 1 if fault == "patch_export" else 2


@pytest.mark.parametrize(
    "argv,output,failure",
    [
        (["program", "a"], "ok\n", None),
        (["python-export"], "ok\n", None),
        (["python-build", "a"], None, None),
        (["python-build", "a"], "error\n", {"code": 1, "stderr": "failed"}),
    ],
)
def test_artifact_expectation_requires_successful_build(argv, output, failure):
    _, task, _ = command()
    task["steps"][0].update(
        args={"argv": argv},
        output=output,
        expected_failure=failure,
        expected_artifact_sha256="a" * 64,
    )
    if output is None:
        task["answer"] = None
    with pytest.raises(ValueError):
        ev.Task.model_validate(task).validate_plan()


@pytest.mark.parametrize(
    "fault,verdict",
    [
        (None, "passed"),
        ("list", "passed"),
        ("list_denied", "passed"),
        ("list_missing", "unverified_effects"),
        ("list_expected", "unverified_effects"),
        ("list_receipt", "unverified_effects"),
        ("list_copy", "unverified_effects"),
        ("list_duplicate", "unverified_effects"),
        ("list_search", "passed"),
        ("read_copy", "unverified_effects"),
        ("build", "passed"),
        ("build_changed", "unverified_effects"),
        ("build_missing", "unverified_effects"),
        ("build_empty", "unverified_effects"),
        ("export", "passed"),
        ("export_changed", "unverified_effects"),
        ("export_renamed", "unverified_effects"),
        ("export_wrong_text", "unverified_effects"),
        ("patch", "passed"),
        ("patch_crlf", "passed"),
        ("patch_wrong_endings", "unverified_effects"),
        ("patch_equivalent", "equivalent_edit"),
        ("patch_different", "unverified_effects"),
        ("patch_wrong_failure", "unverified_effects"),
        ("patch_clipped", "unverified_effects"),
        ("patch_diff", "unverified_effects"),
        ("patch_stale", "unverified_effects"),
        ("patch_receipt", "unverified_effects"),
        ("patch_export", "unverified_effects"),
        ("patch_files", "unverified_effects"),
        ("patch_deny", "passed"),
        ("patch_deny_modified", "unverified_effects"),
        ("handoff", "passed"),
        ("policy", "passed"),
        ("required_check", "passed"),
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
        ("delivery", "passed"),
        ("delivery_missing", "unverified_delivery"),
        ("delivery_stale", "unverified_delivery"),
        ("delivery_other", "unverified_delivery"),
        ("delivery_wrong_answer", "wrong_answer"),
        ("delivery_no_recipient", "collection_error"),
    ],
)
def test_effect_chain(fault, verdict, tmp_path, monkeypatch):
    content = "example\r\n" if fault in ("patch_crlf", "patch_wrong_endings") else "example"
    tree, task, events = command(content)
    if fault == "required_check":
        task["request"]["required_checks"] = [
            ev.ws.Check(**task["steps"][0]["args"], expected_stdout="ok\n").requirement()
        ]
        events[1][1]["origin"] = "required_check"
    session = str(uuid4())
    revisions, version = {1: tree}, 1
    if fault and (fault.startswith("list") or fault == "read_copy"):
        digest = sha256(b"example").hexdigest()
        tool = "workspace_list"
        args = {"query": "", "offset": 0}
        match = {"path": "a", "sha256": digest}
        if fault == "list_search":
            args["query"] = "ample"
            match.update(line=1, text="example", line_sha256=digest)
        page = {"matches": [match], "next": None}
        output = json.dumps(page)
        if fault == "read_copy":
            tool = "workspace_read"
            args = {"path": "a", "offset": 0}
            output = tree["a"]
            page = {"text": output, "next": None, "sha256": digest}
        if fault == "list_expected":
            output = json.dumps({**page, "matches": []})
        proposal = events[1][1]
        proposal["effect"] = "read"
        proposal["call"].pop("input_sha256")
        proposal["call"].update(name=tool, args=args)
        task["steps"] = [{"tool": tool, "args": args, "output": output}]
        result = {"version": 1, **page}
        result["content"] = json.dumps(result)
        if fault == "list_receipt":
            result["matches"] = []
        if fault in ("list_copy", "read_copy"):
            result["content"] = json.dumps({"version": 1, **page, "next": 1})
        if fault == "list_duplicate":
            result["content"] = '{"next":2,' + result["content"][1:]
        events[4][1]["result"] = result
        events.pop(3)  # Observations have no command dispatch.
        if fault == "list_missing":
            events.pop(3)
        if fault == "list_denied":
            task["steps"][0]["output"] = task["answer"] = None
            events[2:] = [("approval.rejected", events[2][1])]
    if fault and fault.startswith(("build", "export")):
        export = fault.startswith("export")
        argv = ["python-export", "result.txt", "a"] if export else ["python-build", "a"]
        step = task["steps"][0]
        step["args"]["argv"] = argv
        step["expected_artifact_sha256"] = sha256(b"43").hexdigest()
        digest = sha256(ev.payload(tree, argv)).hexdigest()
        events[1][1]["call"]["input_sha256"] = events[3][1]["input_sha256"] = digest
        result = events[4][1]["result"]["command"]
        result["input_sha256"] = digest
        item = {"bytes": 2, "sha256": step["expected_artifact_sha256"]}
        if fault.endswith("_changed"):
            item["sha256"] = sha256(b"44").hexdigest()
        if fault == "build_empty":
            item["bytes"] = 0
        if fault != "build_missing":
            result["artifact"] = item
        if export:
            item["name"] = "other.txt" if fault == "export_renamed" else "result.txt"
            text = result.pop("stdout")
            if fault == "export_wrong_text":
                text += "!"
            result["export_stdout_sha256"] = sha256(text.encode()).hexdigest()
    if fault and fault.startswith("patch"):
        revisions, version = repair(tree, task, events, fault)
        if fault == "patch_deny_modified":
            revisions[2] = {"a": "fixed"}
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
    rid, terminal_id = str(uuid4()), str(uuid4())
    delivery = None
    if fault and fault.startswith("delivery"):
        task["require_receipt"] = True
        if fault != "delivery_no_recipient":
            task["request"]["recipient"] = "reader"
        if fault == "delivery_wrong_answer":
            task["answer"] = "a different answer"
        delivery = {
            "recipient": "other" if fault == "delivery_other" else "reader",
            "receipt": None
            if fault == "delivery_missing"
            else {
                "event_id": str(uuid4()) if fault == "delivery_stale" else terminal_id,
                "received_at": "2026-01-01T00:00:01+00:00",
            },
        }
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
    status = "cancelled" if events[-1][0] == "approval.rejected" else "succeeded"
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
                    "delivery": delivery,
                    "session_id": session,
                    "result": "ok" if status == "succeeded" else None,
                    "status": status,
                    "model_usage": {},
                    "guest_allocated": fault == "unreleased",
                    "unconfirmed_command": None,
                },
            )
        if request.url.path == f"/sessions/{session}/workspace":
            number = int(request.url.params["version"])
            files = revisions[number]
            if fault == "patch_files" and number == 2:
                files = {**files, "test.py": "print('ok')"}
            return httpx.Response(
                200, json={"files": files, "version": number, "digest": ev._digest(files)}
            )
        if str(request.url) == base + "/workspace":
            return httpx.Response(
                200,
                json={
                    "run_id": rid,
                    "session_id": session,
                    "run_status": status,
                    "model_usage": {},
                    "image": task["request"]["workspace_image"],
                    "version": version,
                    "digest": ev._digest(revisions[version]),
                    "files": revisions[version],
                },
            )
        assert str(request.url) == base + "/events"
        content = ""
        for i, (kind, data) in enumerate(events, 1):
            seq = i + int(fault == "previous_turn" or (fault == "cursor" and i > 2))
            event = {
                "seq": seq,
                "id": terminal_id if i == len(events) else str(uuid4()),
                "kind": kind,
                "schema_version": 1,
                "session_id": session,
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
    if delivery and fault != "delivery_no_recipient":
        assert row["receipt_match"] == (fault in ("delivery", "delivery_wrong_answer"))
        assert row["delivery_sha256"] == ev._digest(delivery)
        assert row["effects_match"]
        assert row["answer_match"] == (fault != "delivery_wrong_answer")
    else:
        assert "receipt_match" not in row
    if fault == "required_check":
        assert row["choices"]["runtime_checks"] == [1]
        assert row["choices"]["expected"] == row["choices"]["proposed"] == 1
        assert row["effects_match"] and row["answer_match"]
    if fault == "patch_equivalent":
        assert row["effects_match"] and row["answer_match"]
        assert row["choices"]["arguments_matched"] == 2
        assert row["choices"]["different_edits"] == 1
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
