"""An explicit repair can change one source only after a reproduced failure."""

import json
from hashlib import sha256

import psycopg
import pytest
from fake_inference import text, tool_call
from test_authorization import OWNER, instance, rules  # noqa: F401

from polyagent_runtime.executor import payload
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import Limits, StorageError, Store
from polyagent_runtime.workspace import Check, Repair, WorkspaceError, reproduced

ARGV = ["python", "check.py"]
SOURCE = {"calc.py": "return a-b", "check.py": "original check"}
CHANGE = {"kind": "replace", "path": "calc.py", "before": "a-b", "after": "a+b"}


class Guest:
    image = "sha256:" + "a" * 64

    def __init__(self, observation):
        self.observation = observation
        self.inputs = []

    def daemon_id(self):
        return "isolated"

    def run(self, files, argv, *, before_start, check):
        assert argv == ARGV and files["check.py"] == SOURCE["check.py"]
        before_start("c" * 64, self.daemon_id())()
        self.inputs.append(files["calc.py"])
        fixed = files["calc.py"] == "return a+b"
        return {
            "status": "exited",
            "code": 0 if fixed else 1,
            "stdout": "11\n" if fixed else "3\n",
            "stderr": "",
            "stdout_truncated": False,
            "stderr_truncated": False,
            "image": self.image,
            "input_sha256": sha256(payload(files, argv)).hexdigest(),
            **self.observation,
        }


def start(resources, *, observation=None, patch=CHANGE, budget=1, prior=False, target="local"):
    original, fake, worker = resources
    store = Store(original.dsn, workspace_image=Guest.image)
    policy = rules(fake.url)
    policy.workspace = "default"
    for name in ["run_command", "workspace_read", "workspace_patch"]:
        policy.classes["default"].tools.append(name)
        policy.results[name] = "default"
    if target == "external":
        policy.network = "hybrid"
        policy.targets["local"].external = True
    if target != "missing":
        store.install_policy(policy, 0)
    fake.replies[:] = [tool_call(json.dumps({"changes": [patch]}), name="workspace_patch")]
    guest = Guest(observation or {})
    sid = store.create_session(OWNER)
    store.put_workspace(OWNER, sid, SOURCE, 0)

    if prior:
        fake.replies.insert(0, text("VIOLET " + "padding " * 320))
        seed = store.enqueue(
            OWNER, sid, "seed", "remember", "agent", workspace=True, recipient="sender"
        )
        assert Worker(store, worker.gateway, "agent", executor=guest).once()
        assert store.get_run(OWNER, seed)["status"] == "succeeded"

    def submit():
        return store.enqueue(
            OWNER,
            sid,
            "start",
            "repair arithmetic",
            "agent",
            workspace=True,
            recipient="sender",
            repair=Repair(path="calc.py", failure_stdout="3\n"),
            max_tool_calls=4,
            required_checks=[Check(argv=ARGV, expected_stdout="11\n")],
            limits=Limits(requests=budget),
        )

    run = submit()
    assert submit() == run

    def step():
        fresh = Store(original.dsn, workspace_image=Guest.image)
        assert Worker(fresh, worker.gateway, "agent", executor=guest).once()
        return store.get_run(OWNER, run)

    return store, fake, guest, run, step, policy


def grant(store, state, name, accept=True):
    item = state["approval"]
    assert item["call"]["name"] == name
    store.decide(OWNER, item["id"], item["digest"], accept, "review")


@pytest.mark.parametrize(
    "mode", ["finish", "deny", "restore", "wrong_source", "delete", "wrong_before"]
)
def test_bound_repair(instance, mode):  # noqa: F811
    changed = {
        "wrong_source": {"path": "check.py", "before": "original"},
        "delete": {"kind": "delete", "before": "", "after": ""},
        "wrong_before": {"before": "missing"},
    }
    store, fake, guest, run, step, policy = start(
        instance, patch={**CHANGE, **changed.get(mode, {})}
    )
    grant(store, step(), "run_command")
    grant(store, step(), "workspace_read")
    assert not fake.requests
    pending = step()
    (request,) = fake.requests
    assert request["tool_choice"] == "required" and request["parallel_tool_calls"] is False
    (spec,) = request["tools"]
    change = spec["function"]["parameters"]["properties"]["changes"]["items"]["properties"]
    assert change["path"]["enum"] == ["calc.py"] and change["kind"]["enum"] == ["replace"]
    if mode in changed:
        assert pending["error"] == "outside_task" and len(guest.inputs) == 1
        return
    item = pending["approval"]
    assert item["origin"] == "required_proposal"
    assert item["call"]["args"] == {"changes": [CHANGE]}
    grant(store, pending, "workspace_patch", mode != "deny")
    if mode == "deny":
        assert store.get_run(OWNER, run)["status"] == "cancelled" and len(guest.inputs) == 1
        return
    if mode == "restore":
        revoked = policy.model_copy(deep=True)
        revoked.classes["default"].tools.remove("workspace_patch")
        store.install_policy(revoked, 1)
        store.install_policy(policy, 2)
        assert step()["error"] == "policy_changed" and len(guest.inputs) == 1
        return
    pending = step()
    assert pending["checks"][0]["status"] == "stale_revision"
    grant(store, pending, "run_command")
    result = step()
    assert result["result"] == "Check passed on workspace revision 2."
    assert result["result_origin"] == "check_report"
    assert result["checks"][0]["tested"] == 2
    assert guest.inputs == ["return a-b", "return a+b"] and len(fake.requests) == 1
    assert not store.history(OWNER, result["session_id"], "agent", guest.image)
    store.install_policy(policy, 1)
    with pytest.raises(StorageError, match="policy_changed"):
        store.get_run(OWNER, run)


@pytest.mark.parametrize(
    "observation",
    [
        {"code": 0, "stdout": "11\n"},
        {"status": "signalled", "code": -15},
        {"stdout": "other"},
        {"stdout": ""},
        {"stderr": "File not found"},
        {"stdout_truncated": True},
        {"code": 2},
    ],
)
def test_only_the_pinned_failure_can_open_a_repair(instance, observation):  # noqa: F811
    store, fake, guest, _, step, _ = start(instance, observation=observation)
    grant(store, step(), "run_command")
    state = step()
    assert state["status"] == ("succeeded" if observation.get("code") == 0 else "failed")
    assert not fake.requests and guest.inputs == [SOURCE["calc.py"]]


def test_reclaim_after_model_dispatch_cannot_request_another_patch(instance, monkeypatch):  # noqa: F811
    from psycopg import DatabaseError

    store, fake, guest, run, step, _ = start(instance, budget=32)
    grant(store, step(), "run_command")
    grant(store, step(), "workspace_read")

    def lost(*args, **kwargs):
        raise DatabaseError()

    with monkeypatch.context() as scoped:
        scoped.setattr(Store, "request_approval", lost)
        with pytest.raises(DatabaseError):
            step()
    assert len(fake.requests) == 1
    with store._transaction("worker", OWNER) as conn:
        conn.execute("UPDATE runs SET lease_until=clock_timestamp() WHERE id=%s", (run,))
    state = step()
    assert len(fake.requests) == 1
    assert state["error"] == "request_limit" and guest.inputs == [SOURCE["calc.py"]]


def test_checkpoint_cannot_retain_a_repair_result(instance):  # noqa: F811
    from polyagent_runtime.continuity import Continuity

    store, fake, _, _run, step, _ = start(
        instance, observation={"code": 0, "stdout": "11\n"}, prior=True
    )
    grant(store, step(), "run_command")
    finished = step()
    assert finished["status"] == "succeeded"
    sid = finished["session_id"]
    with store._transaction("worker", OWNER) as conn:
        event = conn.execute(
            "SELECT id FROM events WHERE session_id=%s AND kind='run.succeeded' ORDER BY seq LIMIT 1",
            (sid,),
        ).fetchone()["id"]
    spec = Continuity(
        through=event, retain=[{"event": event, "purpose": "decision", "start": 0, "end": 6}]
    )
    fake.replies[:] = [text("done")]
    follow = store.enqueue(
        OWNER, sid, "next", "recall", "agent", workspace=True, recipient="sender", checkpoint=spec
    )
    step()
    assert store.get_run(OWNER, follow)["status"] == "succeeded"
    messages = str(fake.requests[-1]["messages"])
    assert "VIOLET" in messages
    assert "repair arithmetic" not in messages and finished["result"] not in messages


def test_missing_policy_blocks_repair_before_dispatch(instance):  # noqa: F811
    with pytest.raises(StorageError, match="policy_access"):
        start(instance, target="missing")
    assert not instance[1].requests


@pytest.mark.parametrize("tenant,agent", [(1, 2), (2, 1)])
def test_repair_counts_toward_admission(instance, tenant, agent):  # noqa: F811
    with psycopg.connect(instance[0].dsn) as db:
        db.execute(
            """INSERT INTO polyagent.admission_limits(per_tenant,agent,local_runs,demo)
               VALUES(%s,%s,1,1)""",
            (tenant, agent),
        )
    store, _, _, run, step, _ = start(instance)
    with pytest.raises(StorageError, match="queue_full"):
        store.enqueue(OWNER, None, "ordinary", "next", "agent", recipient="sender")
    with store._transaction("worker") as db:
        db.execute("RESET app.repair_worker")
        assert not db.execute("SELECT id FROM runs WHERE id=%s", (run,)).fetchone()
    grant(store, step(), "run_command", accept=False)
    assert store.get_run(OWNER, run)["status"] == "cancelled"
    assert store.enqueue(OWNER, None, "ordinary", "next", "agent", recipient="sender")


def test_mixed_workers_and_external_route(instance):  # noqa: F811
    store, fake, guest, _, step, _ = start(instance, target="external")
    # A legacy worker uses the same service role but lacks the capability setting.
    other = store.enqueue(OWNER, None, "ordinary", "ready", "agent", recipient="sender")
    with store._transaction("worker") as db:
        db.execute("RESET app.repair_worker")
        visible = db.execute(
            "SELECT id FROM runs WHERE mode='agent' AND status='queued' FOR UPDATE SKIP LOCKED"
        ).fetchall()
        assert [item["id"] for item in visible] == [other]
    grant(store, step(), "run_command")
    pending = step()
    assert pending["approval"]["origin"] == "repair_read"
    grant(store, pending, "workspace_read")
    assert step()["error"] == "policy_destination"
    assert len(guest.inputs) == 1 and not fake.requests


def test_pinned_assertion_requires_one_full_matching_traceback():
    trace = (
        'Traceback (most recent call last):\n  File "/work/check.py", line 2, in <module>\n'
        "    assert add(19, 23) == 42\nAssertionError\n"
    )
    check = Check(argv=ARGV, expected_stdout="PASS 42\n")
    repair = Repair(path="calc.py", failure_stderr=trace).requirement(check)
    assert trace not in str(repair)
    observation = {
        "status": "exited",
        "code": 1,
        "stdout": "",
        "stderr": trace,
        "stdout_truncated": False,
        "stderr_truncated": False,
    }
    assert reproduced(repair, observation)
    for changed in (
        {"code": 0},
        {"code": True},
        {"code": 2},
        {"stdout": " "},
        {"stderr": trace.replace("==", " == ")},
        {"stderr_truncated": True},
        {"stdout_truncated": True},
        {"output_withheld": True},
        {"status": "timeout"},
    ):
        assert not reproduced(repair, {**observation, **changed})
    for args in (
        {},
        {"failure_stdout": "3\n", "failure_stderr": trace},
        {"failure_stdout": check.expected_stdout},
        {"failure_stdout": "  "},
        {"failure_stderr": trace.replace("check.py", "calc.py")},
        {"failure_stderr": trace.replace("AssertionError", "NameError")},
        {"failure_stderr": trace + "another failure\n"},
        {"failure_stderr": trace.replace("AssertionError", "AssertionError: password=secret")},
    ):
        with pytest.raises(WorkspaceError):
            Repair(path="calc.py", **args).requirement(check)


def test_revised_repair_keeps_origin_and_requires_a_new_grant(instance):  # noqa: F811
    from secrets import token_urlsafe

    from fastapi.testclient import TestClient

    from polyagent_runtime.api import Principal, create_app

    store, fake, guest, run, step, _ = start(instance, patch={**CHANGE, "after": "a*b"})
    grant(store, step(), "run_command")
    grant(store, step(), "workspace_read")
    item = step()["approval"]
    assert item["call"]["args"]["changes"][0]["after"] == "a*b"
    actors = [
        Principal(
            id=name, tenant=OWNER[0], user=OWNER[1], token=token_urlsafe(), revise=name == "review"
        )
        for name in ("sender", "review")
    ]
    app = create_app(store, actors, instance[2].gateway, mode="agent", embedded_worker=False)
    with TestClient(
        app, headers={"Authorization": "Bearer " + actors[1].token.get_secret_value()}
    ) as api:
        response = api.post(
            "/approvals/" + item["id"] + "/revise",
            json={"digest": item["digest"], "args": {"changes": [CHANGE]}},
        )
        edited = response.raise_for_status().json()
        pending = api.get("/runs/" + run).raise_for_status().json()
        for proposal in (edited, pending["approval"]):
            assert proposal["origin"] == "required_proposal" and proposal["by"] == "review"
            assert proposal["replaces"] == item["id"] and proposal["digest"] != item["digest"]
            assert proposal["call"]["args"] == {"changes": [CHANGE]}
    with pytest.raises(StorageError, match="conflict"):
        store.decide(OWNER, item["id"], item["digest"], True, "review")
    assert guest.inputs == ["return a-b"]
    grant(store, pending, "workspace_patch")
    grant(store, step(), "run_command")
    assert step()["status"] == "succeeded"
    assert guest.inputs == ["return a-b", "return a+b"] and len(fake.requests) == 1
