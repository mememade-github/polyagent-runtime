"""Reopen a long captured stream without replaying the original effect."""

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
            info = json.loads(fake.requests[-1]["messages"][-1]["content"])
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


def test_output_pages_follow_current_policy(instance):  # noqa: F811
    initial, fake, worker = instance
    store = Store(initial.dsn, workspace_image=IMAGE)
    ruleset = rules(fake.url)
    ruleset.workspace = "default"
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
                "stdout": "y" * 1300,
                "stdout_truncated": False,
                "stderr": "short",
                "stderr_truncated": False,
                "image": IMAGE,
                "input_sha256": job["approved"]["input_sha256"],
            }

    store.execute_workspace(run, job["generation"], job["approved"], Fixture())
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
