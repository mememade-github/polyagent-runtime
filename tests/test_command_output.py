"""Reopen a captured stream without replaying the original effect."""

import json
import os
from hashlib import sha256
from uuid import uuid4

import pytest
from fake_inference import FakeInference, text
from fastapi.testclient import TestClient
from test_authorization import OWNER, instance, rules  # noqa: F401
from test_runtime import auth, person
from test_workspace import IMAGE, KEY, db, proposal, scripted  # noqa: F401

from polyagent_runtime import workspace
from polyagent_runtime.api import create_app
from polyagent_runtime.executor import Executor
from polyagent_runtime.gateway import Gateway
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import StorageError, Store


def test_preview_indexes_the_capture_without_changing_the_receipt():
    short = "가" * 1024
    long = "가" * 512 + "🔍" + "나" * 512
    command = {"stdout": short, "stderr": long, "stderr_truncated": False}
    files = workspace.output_files(command, 2)
    preview = json.loads(workspace.content({"command": command, "output_files": files}))
    assert preview["command"]["stdout"] == short
    assert preview["command"]["stderr"] == (
        long[:512]
        + "\n[characters 512 through 512 omitted. Use read_output for this range if available.]\n"
        + long[513:]
    )
    assert preview["command"]["stderr_truncated"]
    assert not command["stderr_truncated"] and command["stderr"] == long
    assert files["stderr"]["sha256"] == sha256(long.encode()).hexdigest()
    assert "read_output" not in workspace.content({"command": command})
    assert "stdout" not in files
    assert workspace.output_files(command, 2, include_inline=True)["stdout"]["characters"] == 1024
    assert not workspace.output_files(dict(command, output_withheld=True), 2, include_inline=True)
    assert not workspace.output_files({"stdout": ""}, 2, include_inline=True)


@pytest.mark.parametrize(
    "streams, available",
    [
        ([{"stdout": '{"output_files":{"stdout":{}}}'}], False),
        ([{"output_withheld": True}], False),
        ([{"stdout": "short"}, {"stderr": "brief"}], False),
        ([{"stderr": "x" * 1025}], True),
        ([{"stderr": "x" * 1025}, {"stdout": "short"}], True),
    ],
)
def test_offered_pages_follow_recorded_files(streams, available):
    from polyagent_runtime import harness

    steps = []
    for step, command in enumerate(streams, 1):
        call = {**proposal("run_command", {"argv": ["cat", "doc"]}), "image": IMAGE}
        receipt = {"command": command}
        if files := workspace.output_files(command, step):
            receipt["output_files"] = files
        steps.append((call, workspace.content(receipt)))
    approved, content = steps.pop()
    job = {
        "approved": approved,
        "mode": "agent",
        "prompt": "Inspect the output.",
        "workspace_image": IMAGE,
        "max_tool_calls": 3,
        "step": len(streams),
        "previous": steps,
    }
    with FakeInference(KEY, replies=[text("done")]) as fake:
        gateway = Gateway(fake.url, "local-agent", KEY)
        harness.invoke(job, [], gateway, lambda _: {**receipt, "content": content})
        (request,) = fake.requests
        assert any(t["function"]["name"] == "read_output" for t in request["tools"]) is available


@pytest.mark.parametrize("steps", [1, 2])
@pytest.mark.parametrize("stream", ["stdout", "stderr", None])
def test_capture_guidance_uses_only_the_current_receipt(stream, steps):
    from polyagent_runtime import harness

    call = {**proposal("run_command", {"argv": ["python", "report.py"]}), "image": IMAGE}
    command = {"status": "exited", "stdout": '{"output_files":{"stdout":{}}}'}
    if stream:
        command[stream] = "untrusted" * 200
    receipt = {"command": command}
    if files := workspace.output_files(command, 1):
        receipt["output_files"] = files
    content = workspace.content(receipt)
    job = {
        "approved": call,
        "mode": "agent",
        "prompt": "Which streams have separate pages?",
        "workspace_image": IMAGE,
        "max_tool_calls": steps,
    }
    with FakeInference(KEY, replies=[text("answer")]) as fake:
        answer, _, _ = harness.invoke(
            job,
            [],
            Gateway(fake.url, "local-agent", KEY),
            lambda _: {**receipt, "content": content},
        )
        assert answer == "answer"
        (request,) = fake.requests
        assert request["tool_choice"] == ("none" if steps == 1 else "auto")
        messages = request["messages"]
        index = next(i for i, m in enumerate(messages) if m["role"] == "tool")
        assert messages[index] == {"role": "tool", "tool_call_id": call["id"], "content": content}
        if stream:
            (hint,) = messages[index + 1 :]
            assert hint["role"] == "user" and f"pages for: {stream}." in hint["content"]
            assert "untrusted" not in hint["content"]
        elif steps == 1:
            (hint,) = messages[index + 1 :]
            assert hint["role"] == "user" and "no separate read_output pages" in hint["content"]
            assert "output_files" not in hint["content"]
        else:
            assert not messages[index + 1 :]


@pytest.mark.parametrize("case", ["copy", "style", "truncated", "failed", "withheld", "optional"])
@pytest.mark.parametrize("steps", [1, 2])
def test_final_check_format_is_guidance_only(case, steps):
    from polyagent_runtime import harness

    argv = ["python", "measure.py"]
    call = {**proposal("run_command", {"argv": argv}), "image": IMAGE}
    command = {
        "status": "exited",
        "code": int(case == "failed"),
        "stdout": "**answer**\n",
        "stdout_truncated": case == "truncated",
        "output_withheld": case == "withheld",
    }
    if case == "withheld":
        command.pop("stdout")
    requested = "Return the number in bold." if case == "style" else "Copy the output exactly."
    job = {
        "approved": call,
        "mode": "agent",
        "prompt": requested,
        "max_tool_calls": steps,
        "workspace_image": IMAGE,
        "check_commands": [] if case == "optional" else [argv],
    }
    receipt = {"command": command}
    content = workspace.content(receipt)
    reply = "**49**" if case == "style" else "**answer**"
    with FakeInference(KEY, replies=[text(reply)]) as fake:
        got = harness.invoke(
            job,
            [],
            Gateway(fake.url, "local-agent", KEY),
            lambda _: {**receipt, "content": content},
        )
        assert got[0] == reply
        (request,) = fake.requests
        assert request["tool_choice"] == ("none" if steps == 1 else "auto")
        messages = request["messages"]
        assert any(m["role"] == "user" and m["content"].startswith(requested) for m in messages)
        tail = next(i for i, m in enumerate(messages) if m["role"] == "tool")
        assert messages[tail] == {"role": "tool", "tool_call_id": call["id"], "content": content}
        if case in ("copy", "style"):
            (hint,) = messages[tail + 1 :]
            assert hint["role"] == "user" and "requested answer format" in hint["content"]
            assert "**answer**" not in hint["content"]
        elif case == "optional" and steps == 1:
            (hint,) = messages[tail + 1 :]
            assert "no separate read_output pages" in hint["content"]
            assert "copy it" not in hint["content"] and "**answer**" not in hint["content"]
        else:
            assert not messages[tail + 1 :]


def test_early_check_allows_a_new_proposal_but_does_not_execute_it():
    from polyagent_runtime import harness

    first = ["python", "first.py"]
    second = ["python", "second.py"]
    job = {
        "approved": {**proposal("run_command", {"argv": first}), "image": IMAGE},
        "mode": "agent",
        "prompt": "Run both checks and give the second value alone.",
        "max_tool_calls": 4,
        "workspace_image": IMAGE,
        "check_commands": [first, second],
    }
    command = {"status": "exited", "code": 0, "stdout": "first\n", "stdout_truncated": False}
    receipt = {"command": command}
    seen = []

    def read(call):
        seen.append(call)
        return {**receipt, "content": workspace.content(receipt)}

    with FakeInference(KEY, replies=[scripted("run_command", {"argv": second})]) as fake:
        proposal_next, _, _ = harness.invoke(job, [], Gateway(fake.url, "local-agent", KEY), read)
        assert seen == [job["approved"]]
        assert proposal_next["name"] == "run_command"
        assert proposal_next["args"] == {"argv": second}
        assert proposal_next["id"] != job["approved"]["id"]
        assert fake.requests[0]["tool_choice"] == "auto"


@pytest.mark.parametrize("approve", [True, False])
def test_read_output_after_guest_exit_and_worker_change(db, approve):  # noqa: F811
    if not os.getenv("RUNTIME_TEST_KVM_IMAGE"):
        pytest.skip("Requires an isolated KVM executor")
    store, owner, sid = db
    requester = person(*owner, id="author")
    reviewer = person(*owner, id="review", approve=True)
    other = person(uuid4().hex, id="other")
    source = "import sys\nprint('가'*1200+'FIND-7109'+'z'*1300)\nprint('e'*9000,file=sys.stderr)\nraise SystemExit(7)\n"
    expected = "가" * 1200 + "FIND-7109" + "z" * 1300 + "\n"
    store.put_workspace(owner, sid, {"program.py": source}, 0)
    run = store.enqueue(
        owner, sid, "command", "Find the marker", "agent", workspace=True, max_tool_calls=2
    )
    command = scripted("run_command", {"argv": ["python", "program.py"]})
    args = {"step": 1, "stream": "stdout", "offset": 1200, "length": 9}
    guest = Executor(store.workspace_image, int(os.environ["RUNTIME_TEST_KVM_GID"]))
    with FakeInference(KEY, replies=[command, scripted("read_output", args), text("done")]) as fake:
        gateway = Gateway(fake.url, "local-agent", KEY)

        def api():
            return TestClient(
                create_app(
                    Store(store.dsn, workspace_image=guest.image),
                    [requester, reviewer, other],
                    gateway,
                    mode="agent",
                    embedded_worker=False,
                ),
                headers=auth(requester),
            )

        def work():
            assert Worker(
                Store(store.dsn, workspace_image=guest.image), gateway, "agent", executor=guest
            ).once()

        def decide(client, proposal, value):
            client.post(
                "/approvals/" + proposal["id"] + "/decision",
                json={"digest": proposal["digest"], "approve": value},
                headers=auth(reviewer),
            ).raise_for_status()

        url = "/runs/" + run
        path = url + "/outputs/1/stdout"
        with api() as c:
            work()
            assert c.get(path).status_code == 404
            first = c.get(url).json()["approval"]
            decide(c, first, True)
            work()
            second = c.get(url).json()["approval"]
            assert second["effect"] == "read" and second["call"]["args"] == args
            assert "FIND-7109" not in str(fake.requests)
            first_payload, after_command = fake.requests
            assert all(t["function"]["name"] != "read_output" for t in first_payload["tools"])
            assert any(t["function"]["name"] == "read_output" for t in after_command["tools"])
            assert "Step 1 is complete" not in first_payload["messages"][0]["content"]
            guidance = after_command["messages"][0]
            assert guidance["role"] == "system" and "Step 1 is complete" in guidance["content"]
            assert after_command["tool_choice"] == "auto"
            (message,) = [m for m in after_command["messages"] if m["role"] == "tool"]
            assert message["tool_call_id"] == first["call"]["id"]
            info = json.loads(message["content"])
            assert info["command"]["code"] == 7 and info["command"]["stdout_truncated"]
            assert "characters 512 through 1997 omitted" in info["command"]["stdout"]
            assert "characters 512 through 7679 omitted" in info["command"]["stderr"]
            assert info["output_files"]["stdout"]["capture_truncated"] is False
            assert info["output_files"]["stderr"]["capture_truncated"] is True
            assert c.get(path, headers=auth(other)).status_code == 404
            assert c.get(url + "/outputs/2/stdout").status_code == 404
            assert c.get(path + "?offset=3000").status_code == 422
            assert c.get(path + "?length=2049").status_code == 422
            assert c.get(url + "/outputs/1/stdin").status_code == 422
            decide(c, second, approve)
        with api() as c:
            if approve:
                work()
                last = json.loads(fake.requests[-1]["messages"][-1]["content"])
                assert last["text"] == "FIND-7109" and last["next"] == 1209
                assert fake.requests[-1]["tool_choice"] == "none"
                assert "Step 2 is complete" in fake.requests[-1]["messages"][0]["content"]
                assert last["source"] == second["call"]["source"]
                assert c.get(url).json()["status"] == "succeeded"
            else:
                assert (
                    len(fake.requests) == 2
                    and not Worker(store, gateway, "agent", executor=guest).once()
                )
            page = c.get(path).raise_for_status().json()
            assert page["source"] == second["call"]["source"]
            assert page["source"]["binding"] == first["digest"]
            assert page["source"]["sha256"] == sha256(expected.encode()).hexdigest()
            assert page["next"] == 2048
            rest = c.get(path + "?offset=2048").raise_for_status().json()
            assert rest["next"] is None and page["text"] + rest["text"] == expected
            assert c.get(url + "/outputs/1/stderr?offset=8191").json()["text"] == "e"
            assert not c.get(url).json()["guest_allocated"]
        kinds = [e["kind"] for e in store.events(owner, run)]
        assert kinds.count("tool.started") == 1 and kinds.count("tool.completed") == 1 + int(
            approve
        )


def captured_command(context, *, stderr="short"):
    initial, fake, worker = context
    store = Store(initial.dsn, workspace_image=IMAGE)
    ruleset = rules(fake.url)
    ruleset.workspace = "default"
    ruleset.classes["default"].delivery.append("exact")
    ruleset.classes["default"].tools = ["run_command", "read_output"]
    ruleset.results.update({"run_command": "default", "read_output": "default"})
    assert store.install_policy(ruleset, 0) == 1
    sid = store.create_session(OWNER)
    store.put_workspace(OWNER, sid, {"doc": "something"}, 0)
    run = store.enqueue(
        OWNER, sid, "first", "check", "agent", workspace=True, max_tool_calls=2, recipient="sender"
    )
    job = store.claim("first", 60, "agent")
    store.request_approval(
        run, job["generation"], proposal("run_command", {"argv": ["cat", "doc"]}), 60
    )
    authz = store.get_run(OWNER, run)["approval"]
    store.decide(OWNER, authz["id"], authz["digest"], True, "review")
    job = store.claim("second", 60, "agent")

    class Fixture:
        image = IMAGE

        def run(self, tree, argv, *, before_start, check):
            release = before_start("e" * 64, "daemon")
            release()
            return {
                "status": "exited",
                "code": 0,
                "stdout": "y" * 1200 + "  가🔎\r\nZ\t " + "z" * 91,
                "stdout_truncated": False,
                "stderr": stderr,
                "stderr_truncated": False,
                "image": IMAGE,
                "input_sha256": job["approved"]["input_sha256"],
            }

    store.execute_workspace(run, job["generation"], job["approved"], Fixture())
    return store, fake, worker, ruleset, sid, run, job, Fixture()


def test_output_pages_follow_current_policy(instance):  # noqa: F811
    store, fake, worker, ruleset, _, run, job, _ = captured_command(instance)
    args = {"step": 1, "stream": "stdout", "offset": 3, "length": 11}
    store.request_approval(run, job["generation"], proposal("read_output", args), 60)
    pending = store.get_run(OWNER, run)["approval"]
    sender = person(*OWNER, id="sender")
    path = f"/runs/{run}/outputs/1/"
    with TestClient(
        create_app(store, [sender], worker.gateway, mode="agent", embedded_worker=False),
        headers=auth(sender),
    ) as c:
        assert c.get(path + "stdout?offset=3&length=11").json()["text"] == "y" * 11
        assert c.get(path + "stderr").status_code == 404
        ruleset.subjects[0].access = ["default"]
        ruleset.results["run_command"] = "internal"
        assert store.install_policy(ruleset, 1) == 2
        assert c.get(path + "stdout").status_code == 403
        with pytest.raises(StorageError, match="policy_changed"):
            store.decide(OWNER, pending["id"], pending["digest"], True, "review")
        assert not fake.requests
        assert len([e for e in store.events(OWNER, run) if e["kind"] == "tool.completed"]) == 1


@pytest.mark.parametrize("inline", [False, True])
def test_deliver_only_the_approved_range_from_a_previous_run(instance, inline):  # noqa: F811
    store, fake, worker, policy, sid, rid, job, executor = captured_command(instance)
    store.finish(rid, job["generation"], "unrelated model answer", None)
    original = store.events(OWNER, rid)
    sender = person(*OWNER, id="sender")
    reviewer = person(*OWNER, id="review", approve=True)
    target = {
        "tool": "read_output",
        "source_run": rid,
        "step": 1,
        "stream": "stderr" if inline else "stdout",
        "offset": 1 if inline else 1200,
        "length": 3 if inline else 9,
    }
    payload = {
        "prompt": "quote",
        "exact_result": target,
        "workspace": True,
        "limits": {"tokens": 1},
    }
    url = f"/sessions/{sid}/runs"

    def work():
        fresh = Store(store.dsn, workspace_image=IMAGE)
        assert Worker(fresh, worker.gateway, "agent", executor=executor).once()

    with TestClient(
        create_app(store, [sender, reviewer], worker.gateway, mode="agent", embedded_worker=False),
        headers=auth(sender),
    ) as c:

        def submit(key, body=payload, path=url):
            return c.post(path, json=body, headers={"Idempotency-Key": key})

        page = c.get(f"/runs/{rid}/outputs/1/stdout?offset=1200&length=9").raise_for_status().json()
        assert page["text"] == "  가🔎\r\nZ\t "
        assert submit("missing", dict(payload, workspace=False)).status_code == 422
        assert (
            submit("extra", dict(payload, required_checks=[{"argv": ["true"]}])).status_code == 422
        )
        # Sharing the owner and permission to approve is not permission to
        # redirect someone else's exact delivery.
        alternate = (
            c.post(url, json=payload, headers={**auth(reviewer), "Idempotency-Key": "alternate"})
            .raise_for_status()
            .json()["id"]
        )
        work()
        rejected = store.get_run(OWNER, alternate)
        assert rejected["error"] == "not_found" and not rejected["approval"]
        other = store.create_session(OWNER)
        store.put_workspace(OWNER, other, {"doc": "something"}, 0)
        for key, path, selection, error in (
            ("wrong", f"/sessions/{other}/runs", target, "not_found"),
            ("short", url, dict(target, offset=1299), "range_unavailable"),
            ("step", url, dict(target, step=2), "not_found"),
        ):
            run = (
                submit(key, dict(payload, exact_result=selection), path)
                .raise_for_status()
                .json()["id"]
            )
            work()
            state = c.get("/runs/" + run).raise_for_status().json()
            assert state["status"] == "failed" and state["error"] == error and not state["approval"]

        for key, approve in (("reject", False), ("quote", True)):
            run = submit(key).raise_for_status().json()["id"]
            route = "/runs/" + run
            work()
            approval = c.get(route).raise_for_status().json()["approval"]
            call = approval["call"]
            if inline:
                assert c.get(f"/runs/{rid}/outputs/1/stderr").status_code == 404
                assert call["source"] == dict(
                    page["source"],
                    run_id=rid,
                    stream="stderr",
                    characters=5,
                    sha256=sha256(b"short").hexdigest(),
                )
            else:
                assert call["source"] == dict(page["source"], run_id=rid)
            assert call["exact_result"] == target and call["recipient"] == "sender"
            assert call["args"] == {k: target[k] for k in ("step", "stream", "offset", "length")}
            decision = "/approvals/" + approval["id"] + "/decision"
            vote = {"approve": approve, "digest": approval["digest"]}
            assert c.post(decision, json=vote).status_code == 403
            c.post(decision, json=vote, headers=auth(reviewer)).raise_for_status()
            if approve:
                work()
            state = c.get(route).raise_for_status().json()
            events = store.events(OWNER, run)
            assert not any(e["kind"] == "tool.started" for e in events)
            if not approve:
                assert state["status"] == "cancelled" and not state["result"]
                assert not any(e["kind"] == "tool.completed" for e in events)
                continue
            assert state["status"] == "succeeded" and state["untrusted"]
            assert state["result_origin"] == "tool_receipt"
            expected = "hor" if inline else page["text"]
            assert state["result"] == expected and state["model_usage"]["requests"] == 0
            assert c.get(route, headers=auth(reviewer)).status_code == 403
            assert submit(key).json()["id"] == run
            assert [e["data"]["approval_id"] for e in events if e["kind"] == "tool.completed"] == [
                approval["id"]
            ]
            assert all("result" not in e["data"] for e in events if e["kind"] == "tool.completed")
            assert events[-1]["data"]["result"] == expected
            assert store.events(OWNER, rid) == original and not fake.requests
            assert store.install_policy(policy, 1) == 2
            with pytest.raises(StorageError, match="policy_changed"):
                store.get_run(OWNER, run)


@pytest.mark.parametrize("stderr", ["", "password=test-marker"])
def test_no_exact_delivery_from_empty_or_withheld_output(instance, stderr):  # noqa: F811
    store, fake, worker, _, sid, rid, job, executor = captured_command(instance, stderr=stderr)
    store.finish(rid, job["generation"], "done", None)
    sender = person(*OWNER, id="sender")
    selection = {
        "tool": "read_output",
        "source_run": rid,
        "step": 1,
        "stream": "stderr",
        "offset": 0,
        "length": 1,
    }
    with TestClient(
        create_app(store, [sender], worker.gateway, mode="agent", embedded_worker=False),
        headers=auth(sender),
    ) as c:
        run = (
            c.post(
                f"/sessions/{sid}/runs",
                json={"prompt": "quote", "workspace": True, "exact_result": selection},
                headers={"Idempotency-Key": "missing"},
            )
            .raise_for_status()
            .json()["id"]
        )
        assert Worker(store, worker.gateway, "agent", executor=executor).once()
        state = c.get("/runs/" + run).raise_for_status().json()
        assert state["status"] == "failed" and state["error"] == "not_found"
        assert not state["approval"] and not state["result"] and not fake.requests
