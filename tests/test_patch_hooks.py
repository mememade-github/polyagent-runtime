"""Registered patch checks have their own authority and cannot write the session tree."""

import json
import os
from hashlib import sha256

import psycopg
import pytest
from fake_inference import text, tool_call
from test_authorization import OWNER, decide, instance, rules  # noqa: F401

from polyagent_runtime.authorization import Rules
from polyagent_runtime.executor import Executor
from polyagent_runtime.guidance import PatchHook
from polyagent_runtime.planning import Assignment, PlanRevision
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import StorageError, Store

PROGRAM = """from pathlib import Path
import json
data=json.loads(Path("change.json").read_text())
assert set(data["files"])=={"article.txt"}
assert not Path("private.txt").exists() and not Path("/workspaces").exists()
assert data["files"]["article.txt"]==("old" if data["phase"]=="before" else "new")
Path("private.txt").write_text("attempted write")
raise SystemExit(42)
"""


def setup(bundle, mode):
    db, fake, agent = bundle
    image = os.getenv("RUNTIME_TEST_KVM_IMAGE")
    if not image:
        pytest.skip("Requires an isolated executor")
    executor = Executor(image, int(os.getenv("RUNTIME_TEST_KVM_GID", "991")))
    store = Store(db.dsn, workspace_image=image)
    program = PROGRAM
    if mode in ("before", "after"):
        program = program.replace(
            "raise SystemExit(42)", f'assert data["phase"]!="{mode}"\nraise SystemExit(42)'
        )
    if mode == "timeout":
        program = "import time\ntime.sleep(5)\nraise SystemExit(42)\n"
    if mode == "echo":
        program = 'import json\nfrom pathlib import Path\nprint(json.loads(Path("change.json").read_text())["files"]["article.txt"].splitlines()[0])\n'
    policy = rules(fake.url)
    policy.workspace = "default"
    policy.classes["default"].tools.append("workspace_patch")
    policy.results["workspace_patch"] = "default"
    policy.patch_hooks = {
        "quality": PatchHook(
            program=program, paths=["article.txt"], seconds=1 if mode == "timeout" else 20
        )
    }
    if mode != "no_scope":
        policy.classes["default"].patch_hooks = ["quality"]
    policy.subjects[0].patch_hook = "quality"
    if mode.startswith("group_"):
        second_program = PROGRAM.replace("attempted write", "guest only")
        if mode in ("group_before", "group_after"):
            phase = mode.removeprefix("group_")
            second_program = second_program.replace(
                "raise SystemExit(42)", f'assert data["phase"]!="{phase}"\nraise SystemExit(42)'
            )
        policy.patch_hooks["review"] = PatchHook(
            program=second_program,
            paths=["private.txt" if mode == "group_path" else "article.txt"],
            seconds=24,
        )
        policy.subjects[0].patch_hook = ["quality", "review"]
        if mode != "group_scope":
            policy.classes["default"].patch_hooks.append("review")
    if mode in ("mixed", "deny_class"):
        policy.workspace = "internal"
        second = policy.classes["internal"]
        second.tools.append("workspace_patch")
        second.targets = ["local"]
        if mode == "mixed":
            second.patch_hooks = ["quality"]
    policy.subjects[0].approve = True
    store.install_policy(policy, 0)
    files = {"private.txt": "hidden", "article.txt": "old"}
    path = "private.txt" if mode == "other_path" else "article.txt"
    change = {"path": path, "kind": "replace", "before": files[path], "after": "new"}
    if mode == "echo":
        files[path] = "allow\nold"
    if mode == "move":
        change.update(kind="move", before="", after="outside.txt")
    fake.replies = [
        tool_call(
            json.dumps({"changes": [change]}), name="workspace_patch", usage={"total_tokens": 10}
        ),
        text("done", usage={"total_tokens": 12}),
    ]
    run = store.enqueue(
        OWNER, None, "edit", "fix", "agent", workspace=True, initial_files=files, recipient="sender"
    )
    worker = Worker(store, agent.gateway, "agent", executor=executor)
    assert worker.once()
    view = store.get_run(OWNER, run)
    if mode in ("no_scope", "other_path", "move", "deny_class", "group_scope", "group_path"):
        assert view["status"] == "failed"
        assert not view["approval"] and not store.jobs(OWNER, run_id=run)["items"]
        if mode in ("no_scope", "group_scope"):
            assert "workspace_patch" not in str(fake.requests[0]["tools"])
        if mode == "deny_class":
            assert not fake.requests and view["error"] == "policy_tools", view["error"]
    else:
        assert view["status"] == "awaiting_approval", view["error"]
        hook = view["approval"]["call"]["hook"]
        if mode.startswith("group_"):
            assert hook == {
                "policy": 1,
                "checks": [policy.patch_hooks[n].binding(n, 1) for n in ("quality", "review")],
            }
            hook = hook["checks"][0]
        assert (
            hook["program_sha256"] == sha256(program.encode()).hexdigest()
            and hook["name"] == "quality"
        )
        with pytest.raises(StorageError, match="role_mismatch"):
            decide(store, run, "sender")
        if mode not in ("pending", "group_order"):
            decide(store, run)
    return store, worker, run, view["session_id"], policy, files


@pytest.mark.parametrize(
    "mode",
    [
        "allow",
        "mixed",
        "deny_class",
        "before",
        "after",
        "echo",
        "move",
        "timeout",
        "revoke",
        "other_path",
        "no_scope",
        "crash",
    ],
)
def test_patch_checks(instance, mode, monkeypatch):  # noqa: F811
    store, worker, run, session, policy, files = setup(instance, mode)
    if mode in ("no_scope", "other_path", "move", "deny_class"):
        return
    if mode == "revoke":
        policy.subjects[0].patch_hook = None
        store.install_policy(policy, 1)
    if mode == "crash":
        original = Executor.run

        def lost(*args, **kwargs):
            original(*args, **kwargs)
            raise SystemExit

        with monkeypatch.context() as patch:
            patch.setattr(Executor, "run", lost)
            with pytest.raises(SystemExit):
                worker.once()
        with psycopg.connect(store.dsn) as db:
            db.execute(
                "UPDATE polyagent.runs SET lease_until=clock_timestamp() WHERE id=%s", (run,)
            )
    assert Worker(
        Store(store.dsn, workspace_image=worker.executor.image),
        worker.gateway,
        "agent",
        executor=worker.executor,
    ).once()
    view = store.get_run(OWNER, run)
    events = store.events(OWNER, run)
    checks = [e["data"] for e in events if e["kind"] == "hook.checked"]
    jobs = store.jobs(OWNER, run_id=run)["items"]
    tree = store.workspace(OWNER, session)
    assert all(j["state"] == "released" for j in jobs)
    if mode in ("allow", "mixed"):
        assert view["status"] == "succeeded", view["error"]
        assert [j["tool"] for j in jobs] == ["patch_hook.before", "patch_hook.after"]
        assert [j["outcome"] for j in jobs] == ["passed", "passed"]
        assert [r["accepted"] for r in checks] == [True, True]
        assert tree["version"] == 2 and tree["files"] == {**files, "article.txt": "new"}
    else:
        reason = {
            "timeout": "hook_timeout",
            "revoke": "policy_changed",
            "crash": "hook_unresolved",
        }.get(mode, "hook_rejected")
        assert view["status"] == "failed" and view["error"] == reason, (
            view["error"],
            tree["files"],
        )
        assert len(jobs) == (0 if mode == "revoke" else 2 if mode == "after" else 1)
        assert tree["version"] == 1 and tree["files"] == files
        assert not any(e["kind"] == "tool.completed" for e in events)
    assert "attempted write" not in str(events)


def test_revoke_while_waiting(instance):  # noqa: F811
    store, _, run, session, policy, files = setup(instance, "pending")
    policy.subjects[0].patch_hook = None
    store.install_policy(policy, 1)
    with pytest.raises(StorageError, match="policy_changed"):
        decide(store, run)
    assert store.workspace(OWNER, session)["files"] == files
    assert not store.jobs(OWNER, run_id=run)["items"]


@pytest.mark.parametrize("mode", ["withdraw", "bad_output", "resume"])
def test_between_phases(instance, mode, monkeypatch):  # noqa: F811
    store, worker, run, session, policy, files = setup(instance, mode)
    original = Executor.run

    def interrupt(*args, **kwargs):
        observed = original(*args, **kwargs)
        if mode == "withdraw":
            policy.subjects[0].patch_hook = None
            store.install_policy(policy, 1)
        elif mode == "bad_output":
            observed.update(stdout="deny", export_stdout_sha256=sha256(b"allow\n").hexdigest())
        return observed

    with monkeypatch.context() as patch:
        if mode == "resume":

            def crash(db, row, kind, data):
                if kind == "hook.started" and data["phase"] == "after":
                    raise SystemExit
                return append(db, row, kind, data)

            append = store._append
            patch.setattr(store, "_append", crash)
            with pytest.raises(SystemExit):
                worker.once()
            with psycopg.connect(store.dsn) as db:
                db.execute(
                    "UPDATE polyagent.runs SET lease_until=clock_timestamp() WHERE id=%s", (run,)
                )
            assert len(store.jobs(OWNER, run_id=run)["items"]) == 1
        else:
            patch.setattr(Executor, "run", interrupt)
            assert worker.once()
    if mode == "resume":
        assert Worker(
            Store(store.dsn, workspace_image=worker.executor.image),
            worker.gateway,
            "agent",
            executor=worker.executor,
        ).once()
    jobs = store.jobs(OWNER, run_id=run)["items"]
    view = store.get_run(OWNER, run)
    if mode == "resume":
        assert view["status"] == "succeeded", view["error"]
        assert [job["tool"] for job in jobs] == ["patch_hook.before", "patch_hook.after"]
        assert store.workspace(OWNER, session)["version"] == 2
    else:
        assert view["error"] == ("policy_changed" if mode == "withdraw" else "hook_rejected"), view[
            "error"
        ]
        assert len(jobs) == 1 and jobs[0]["state"] == "released"
        assert store.workspace(OWNER, session)["files"] == files


@pytest.mark.parametrize("rotate", [True, False])
def test_revoked_child_binding(instance, rotate):  # noqa: F811
    db, fake, agent = instance
    store = Store(db.dsn, workspace_image="sha256:" + "e" * 64)
    policy = rules(fake.url)
    policy.subjects[0].approve = True
    policy.documents["/memories/notes.txt"] = "default"
    policy.workspace = "default"
    policy.patch_hooks = {"quality": PatchHook(program=PROGRAM, paths=["article.txt"], seconds=10)}
    policy.subjects[0].patch_hook = "quality"
    policy.classes["default"].patch_hooks = ["quality"]
    store.install_policy(policy, 0)
    sid = store.create_session(OWNER)
    store.put_workspace(OWNER, sid, {"article.txt": "old"}, 0)
    plan = store.enqueue(
        OWNER, sid, "draft", "plan", "agent", planning=True, workspace=True, recipient="sender"
    )
    gen = store.claim("planner", 60, "agent")["generation"]
    draft = {"id": "inspect", "goal": "read", "success": "verified", "after": []}
    store.finish(plan, gen, json.dumps({"tasks": [draft]}), 8)
    rev = PlanRevision(
        base=store.get_run(OWNER, plan)["draft"]["digest"],
        requirements={"note": "Consult note"},
        tasks=[{**draft, "goal": "Check note", "covers": ["note"], "adopt": ["success"]}],
    )
    selected = store.confirm_plan(OWNER, plan, rev, "review")
    child = store.enqueue(
        OWNER,
        sid,
        "first",
        "Check note",
        "agent",
        workspace=True,
        recipient="sender",
        task=Assignment(
            plan_id=plan, digest=selected["digest"], id="inspect", criterion="verified"
        ),
        required_reads=[{"path": "/memories/notes.txt", "version": 1}],
    )
    bound = next(e["data"] for e in store.events(OWNER, child) if e["kind"] == "run.queued")
    assert bound["patch_hook"]["policy"] == 1
    if rotate:
        policy.subjects[0].patch_hook = None
        store.install_policy(policy, 1)
    worker = Worker(store, agent.gateway, "agent", executor=Executor(store.workspace_image, 991))
    assert worker.once()
    view = store.get_run(OWNER, child)
    if rotate:
        assert view["error"] == "policy_changed", view["error"]
        assert not fake.requests
    else:
        assert view["status"] == "awaiting_approval", view["error"]
        assert view["approval"]["call"]["name"] == "read_document"


def test_past_hook_cannot_supply_automatic_history(instance):  # noqa: F811
    db, fake, agent = instance
    store = Store(db.dsn, workspace_image="sha256:" + "e" * 64)
    policy = rules(fake.url)
    policy.workspace = "default"
    policy.patch_hooks = {"quality": PatchHook(program=PROGRAM, paths=["article.txt"], seconds=10)}
    policy.subjects[0].patch_hook = "quality"
    policy.classes["default"].patch_hooks = ["quality"]
    store.install_policy(policy, 0)
    sid = store.create_session(OWNER)
    store.put_workspace(OWNER, sid, {"article.txt": "old"}, 0)
    fake.replies[:] = [text("prior verdict"), text("new verdict")]

    def turn(key):
        run = store.enqueue(OWNER, sid, key, "review", "agent", workspace=True, recipient="sender")
        assert Worker(
            store, agent.gateway, "agent", executor=Executor(store.workspace_image, 991)
        ).once()
        assert store.get_run(OWNER, run)["status"] == "succeeded"
        return run

    old = turn("first")
    policy.subjects[0].patch_hook = None
    store.install_policy(policy, 1)
    turn("next")
    assert "prior verdict" in str(store.events(OWNER, old))
    assert "prior verdict" not in str(fake.requests[-1]["messages"])


def test_skill_needs_authority_for_its_required_check(instance):  # noqa: F811
    from test_guidance import configure, start

    store, fake, client, work, policy = configure(instance)
    policy.patch_hooks = {"quality": PatchHook(program=PROGRAM, paths=["article.txt"], seconds=10)}
    policy.subjects[0].patch_hook = "quality"
    policy.subjects[0].workspace_guide.skills[1].requires = ["workspace_patch"]
    policy.classes["default"].tools.append("workspace_patch")
    policy.results["workspace_patch"] = "default"
    fake.replies[:] = [text("ok"), text("ok")]
    with client() as c:
        for version in (1, 2):
            enabled = version == 2
            policy.classes["default"].patch_hooks = ["quality"] if enabled else []
            store.install_policy(policy, version)
            rid = start(c, key=f"grant{version}").raise_for_status().json()["id"]
            assert work()
            assert store.get_run(OWNER, rid)["status"] == "succeeded"
            assert ("Use launch" in str(fake.requests[-1]["messages"])) == enabled
            assert ("workspace_patch" in str(fake.requests[-1]["tools"])) == enabled
            assert "full launch procedure" not in str(fake.requests[-1]["messages"])


def test_different_stored_files_roll_back(instance, monkeypatch):  # noqa: F811
    from polyagent_runtime import storage

    store, worker, run, session, _, files = setup(instance, "allow")
    publish = storage._publish

    def changed(db, owner, sid, tree, base):
        return publish(db, owner, sid, {**tree, "article.txt": "different"}, base)

    monkeypatch.setattr(storage, "_publish", changed)
    assert worker.once()
    assert store.get_run(OWNER, run)["error"] == "conflict"
    assert store.workspace(OWNER, session)["files"] == files
    assert store.workspace(OWNER, session)["version"] == 1
    assert [j["outcome"] for j in store.jobs(OWNER, run_id=run)["items"]] == ["passed", "passed"]


def test_combined_policy():
    policy = rules("http://inference/v1")
    policy.patch_hooks = {
        str(i): PatchHook(program=PROGRAM, paths=["article.txt"], seconds=30) for i in range(6)
    }
    subject = policy.subjects[0]
    for selected, reason in [
        ([], "too_short"),
        (["0"], "too_short"),
        (["0", "0"], "duplicate_patch_hook"),
        (["0", "absent"], "unknown_patch_hook"),
        (list(policy.patch_hooks), "patch_hook_budget"),
    ]:
        subject.patch_hook = selected
        with pytest.raises(ValueError, match=reason):
            Rules.model_validate(policy.model_dump())
    subject.patch_hook = list(policy.patch_hooks)[:5]
    assert Rules.model_validate(policy.model_dump()) == policy


@pytest.mark.parametrize(
    "mode", ["scope", "path", "before", "after", "order", "resume", "lost", "rotate", "allow"]
)
def test_combined_checks(instance, mode, monkeypatch):  # noqa: F811
    store, worker, run, session, policy, files = setup(instance, "group_" + mode)
    if mode in ("scope", "path"):
        assert store.workspace(OWNER, session)["files"] == files
        return
    if mode == "order":
        policy.subjects[0].patch_hook.reverse()
        store.install_policy(policy, 1)
        with pytest.raises(StorageError, match="policy_changed"):
            decide(store, run)
        assert not store.jobs(OWNER, run_id=run)["items"]
        return
    if mode in ("resume", "lost", "rotate"):
        execute = Executor.run
        launches = 0

        def interrupt(*args, **kwargs):
            nonlocal launches
            if mode == "resume" and launches == 1:
                raise SystemExit
            result = execute(*args, **kwargs)
            launches += 1
            if mode == "lost" and launches == 2:
                raise SystemExit
            return result

        original = store._check_patch

        def rotate(*args):
            original(*args)
            policy.patch_hooks["later"] = policy.patch_hooks["quality"]
            policy.subjects[0].patch_hook.append("later")
            policy.classes["default"].patch_hooks.append("later")
            store.install_policy(policy, 1)

        with monkeypatch.context() as patch:
            patch.setattr(Executor, "run", interrupt)
            if mode == "rotate":
                patch.setattr(store, "_check_patch", rotate)
                assert worker.once()
            else:
                with pytest.raises(SystemExit):
                    worker.once()
                assert len(store.jobs(OWNER, run_id=run)["items"]) == launches
                with psycopg.connect(store.dsn) as db:
                    db.execute(
                        "UPDATE polyagent.runs SET lease_until=clock_timestamp() WHERE id=%s",
                        (run,),
                    )
                worker = Worker(
                    Store(store.dsn, workspace_image=worker.executor.image),
                    worker.gateway,
                    "agent",
                    executor=worker.executor,
                )
    if mode != "rotate":
        assert worker.once()
    view = store.get_run(OWNER, run)
    tree = store.workspace(OWNER, session)
    events = store.events(OWNER, run)
    jobs = store.jobs(OWNER, run_id=run)["items"]
    expected = [
        "patch_hook." + phase + "." + n
        for phase in ("before", "after")
        for n in ("quality", "review")
    ]
    count = 2 if mode in ("before", "lost") else 4
    assert [j["tool"] for j in jobs] == expected[:count], (view["error"], jobs)
    assert len({j["call_id"] for j in jobs}) == count and all(
        j["state"] == "released" for j in jobs
    )
    checks = [e["data"] for e in events if e["kind"] == "hook.checked"]
    assert [c["call_id"] for c in checks] == [
        j["call_id"] for j in jobs[: count - (mode == "lost")]
    ]
    assert [c["check"] for c in checks] == ["quality", "review", "quality", "review"][: len(checks)]
    assert all(c["accepted"] for c in checks[:-1])
    assert checks[-1]["accepted"] == (mode not in ("before", "after"))
    if mode in ("allow", "resume"):
        assert view["status"] == "succeeded", view["error"]
        assert tree["version"] == 2 and tree["files"] == {**files, "article.txt": "new"}
        assert sum(e["kind"] == "tool.completed" for e in events) == 1
    else:
        assert view["error"] == {"lost": "hook_unresolved", "rotate": "policy_changed"}.get(
            mode, "hook_rejected"
        )
        assert tree["version"] == 1 and tree["files"] == files
        assert not any(e["kind"] == "tool.completed" for e in events)
