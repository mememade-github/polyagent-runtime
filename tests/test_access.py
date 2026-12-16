"""Read the same durable records through separate credentials and live policy rotations."""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from fake_inference import tool_call
from fastapi.testclient import TestClient
from test_authorization import ANSWER, DOC, NOTE, OWNER, READ, decide, instance, rules  # noqa: F401

from polyagent_runtime.api import Principal, create_app


def test_artifact_listing_requires_current_delivery_and_workspace_access(instance):  # noqa: F811
    store, fake, worker = instance
    actor = Principal(id="sender", tenant=OWNER[0], user=OWNER[1], token=token_urlsafe())
    path = f"/sessions/{store.create_session(OWNER)}/artifacts"
    settings = rules(fake.url)
    for label in settings.classes.values():
        label.delivery = ["artifact"]
    store.install_policy(settings, 0)
    app = create_app(store, [actor], worker.gateway, mode="agent", embedded_worker=False)
    headers = {"Authorization": "Bearer " + actor.token.get_secret_value()}
    with TestClient(app, headers=headers) as api:
        assert api.get(path).json() == {"items": [], "next": None}
        settings.classes["internal"].delivery = []
        store.install_policy(settings, 1)
        assert api.get(path).status_code == 403
        settings.classes["internal"].delivery = ["artifact"]
        settings.subjects[0].access = ["default"]
        store.install_policy(settings, 2)
        assert api.get(path).status_code == 403
        settings.subjects[0].access.append("internal")
        store.install_policy(settings, 3)
        assert api.get(path).status_code == 200


def test_owner_credentials_do_not_share_clearance(instance):  # noqa: F811
    store, fake, worker = instance
    high = Principal(id="sender", tenant=OWNER[0], user=OWNER[1], token=token_urlsafe())
    low = Principal(id="low", tenant=OWNER[0], user=OWNER[1], token=token_urlsafe())

    def auth(person):
        return {"Authorization": "Bearer " + person.token.get_secret_value()}

    settings = rules(fake.url)
    settings.subjects.append(
        settings.subjects[0].model_copy(update={"id": "low", "access": ["default"]})
    )
    settings.classes["internal"].targets = ["local"]
    store.install_policy(settings, 0)
    app = create_app(store, [high, low], worker.gateway, mode="agent", embedded_worker=False)
    with TestClient(app, headers=auth(high)) as api:
        assert api.get(DOC).json()["content"] == NOTE
        assert api.get(DOC, headers=auth(low)).status_code == 403
        r = api.post(
            "/runs",
            headers={"Idempotency-Key": "key"},
            json={"mode": "agent", "request": {"prompt": "read", "allow_questions": True}},
        )
        run = r.raise_for_status().json()["id"]
        assert worker.once()
        path = f"/runs/{run}"
        assert api.get(path, headers=auth(low)).status_code == 200
        decide(store, run)
        assert worker.once()
        assert NOTE in api.get(path + "/events").text
        for route in [path, path + "/events"]:
            denied = api.get(route, headers=auth(low))
            assert denied.status_code == 403 and NOTE not in denied.text
        settings.subjects.pop(0)
        store.install_policy(settings, 1)
        for route in [DOC, path, path + "/events", "/inbox"]:
            denied = api.get(route)
            assert denied.status_code == 403 and NOTE not in denied.text
        assert api.post("/sessions").status_code == 403
        assert api.get("/health/live").is_success


def test_new_memory_stays_restricted_when_marker_is_removed(instance):  # noqa: F811
    store, fake, worker = instance
    high = Principal(id="sender", tenant=OWNER[0], user=OWNER[1], token=token_urlsafe())
    low = Principal(id="low", tenant=OWNER[0], user=OWNER[1], token=token_urlsafe())
    settings = rules(fake.url)
    settings.documents[DOC] = "default"
    settings.subjects.append(
        settings.subjects[0].model_copy(update={"id": "low", "access": ["default"]})
    )
    store.install_policy(settings, 0)
    headers = {"Authorization": "Bearer " + low.token.get_secret_value()}
    app = create_app(store, [high, low], worker.gateway, mode="agent", embedded_worker=False)
    with TestClient(
        app, headers={"Authorization": "Bearer " + high.token.get_secret_value()}
    ) as api:
        assert api.get(DOC, headers=headers).json()["content"] == NOTE
        data = {"if_version": 1, "content": "SENSITIVE value"}
        assert api.put(DOC, headers=headers, json=data).status_code == 403
        assert api.put(DOC, json=data).json()["version"] == 2
        settings.markers.clear()
        store.install_policy(settings, 1)
        assert api.get(DOC, headers=headers).status_code == 403
        assert (
            api.put(
                DOC, headers=headers, json={"if_version": 2, "content": "overwrite"}
            ).status_code
            == 403
        )
        assert api.get(DOC).json()["content"] == data["content"]
        assert api.get("/memories/unregistered.txt").status_code == 403


def test_authorized_transfer_and_independent_viewer_rotation(instance, tmp_path):  # noqa: F811
    import pgserver
    from fake_inference import text

    from polyagent_runtime.executor import Executor
    from polyagent_runtime.relocation import Pair
    from polyagent_runtime.runner import Worker
    from polyagent_runtime.storage import Store, _digest

    db, fake, base = instance
    image = "sha256:" + "b" * 64
    local = Store(db.dsn, workspace_image=image)
    policy = rules(fake.url)
    policy.workspace = "default"
    policy.classes["internal"].targets = ["local"]
    policy.classes["internal"].tools = ["read_document"]
    policy.subjects.extend(
        [
            policy.subjects[0].model_copy(update=record)
            for record in ({"id": "receiver"}, {"id": "member", "user": "other"})
        ]
    )
    local.install_policy(policy, 0)
    pair = Pair(
        source="pc",
        server="east",
        tenant=OWNER[0],
        user=OWNER[1],
        approver="review",
        receiver="receiver",
        secret=token_urlsafe(),
    )

    def principal(name, **kwargs):
        return Principal(
            id=name,
            tenant=OWNER[0],
            user=kwargs.pop("user", OWNER[1]),
            token=token_urlsafe(),
            **kwargs,
        )

    sender = principal("sender")
    receiver = principal("receiver")
    reviewer = principal("review", approve=True)
    member = principal("member", user="other", review_owner=OWNER[1])

    def auth(person):
        return {"Authorization": "Bearer " + person.token.get_secret_value()}

    def app(store, people, **opts):
        return create_app(
            store, people, base.gateway, pair=pair, mode="agent", embedded_worker=False, **opts
        )

    with pgserver.get_server(tmp_path / "remote") as server:
        remote = Store(server.get_uri(), workspace_image=image)
        remote.migrate()
        remote.install_policy(policy, 0)
        with (
            TestClient(
                app(local, [sender, reviewer], workstation="pc"), headers=auth(reviewer)
            ) as pc,
            TestClient(app(remote, [receiver, reviewer, member]), headers=auth(receiver)) as dest,
        ):
            profile = pc.get("/workstation", headers=auth(sender)).raise_for_status().json()
            request = {
                "target": _digest(profile),
                "binding": "1" * 64,
                "labels": {"visible": "synthetic"},
                "files": {"visible": "one"},
                "classification": "synthetic",
                "prompt": "read",
                "max_tool_calls": 1,
            }
            rid = (
                pc.post(
                    "/workstation/runs",
                    json=request,
                    headers={**auth(sender), "Idempotency-Key": "f"},
                )
                .raise_for_status()
                .json()["id"]
            )
            worker = Worker(local, base.gateway, "agent", executor=Executor(image, 991))
            assert worker.once()
            approval = pc.get("/runs/" + rid).raise_for_status().json()["approval"]
            pc.post(
                "/approvals/" + approval["id"] + "/decision",
                json={"digest": approval["digest"], "approve": True},
            ).raise_for_status()
            assert worker.once()
            path = f"/runs/{rid}/transfer"
            offer = {
                "target": dest.get("/arrival").raise_for_status().json(),
                "files": ["visible"],
                "history": [],
                "prompt": "continue",
                "max_tool_calls": 1,
            }
            assert pc.post(path, json=offer).status_code == 403
            for cls in policy.classes.values():
                cls.delivery = ["transfer", "share"]
            local.install_policy(policy, 1)
            assert pc.post(path, json=offer).status_code == 409
            remote.install_policy(policy, 1)
            offer["target"] = dest.get("/arrival").raise_for_status().json()
            draft = pc.post(path, json=offer).raise_for_status().json()
            assert DOC not in str(draft) and NOTE not in str(draft)
            assert draft["manifest"]["handling"]["labels"] == ["default", "internal"]
            packet = (
                pc.post(path, json={**offer, "approve": draft["operation"]})
                .raise_for_status()
                .json()
            )
            receipt = dest.post("/arrival", json=packet).raise_for_status().json()
            rid = receipt["body"]["id"]
            pc.post(path + "/receipt", json=receipt).raise_for_status()
            fake.replies.append(text("summary only", usage={"total_tokens": 10}))
            assert Worker(remote, base.gateway, "agent", executor=Executor(image, 991)).once()
            assert DOC not in str(fake.requests[-1]) and NOTE not in str(fake.requests[-1])
            path = f"/runs/{rid}/shares"
            selection = {
                "id": uuid4().hex,
                "viewer_user": member.user,
                "viewer": member.id,
                "classification": "synthetic",
                "seconds": 60,
                "result": True,
                "history": False,
                "files": [],
            }
            draft = (
                dest.post(path, json=selection, headers=auth(reviewer)).raise_for_status().json()
            )
            grant = (
                dest.post(
                    path, json={**selection, "approve": draft["digest"]}, headers=auth(reviewer)
                )
                .raise_for_status()
                .json()
            )
            link = grant["path"]
            assert (
                dest.get(link, headers=auth(member)).raise_for_status().json()["result"]
                == "summary only"
            )
            # Even an identical reinstallation invalidates the signed target.
            remote.install_policy(policy, 2)
            assert dest.post("/arrival", json=packet).status_code == 409
            policy.workspace = "internal"
            policy.classes["internal"].delivery = ["share"]
            policy.subjects[-1].access = ["default"]
            remote.install_policy(policy, 3)
            assert dest.get(link, headers=auth(member)).status_code == 403
            assert dest.post("/arrival", json=packet).status_code == 409
            policy.subjects[-1].access = ["default", "internal"]
            remote.install_policy(policy, 4)
            assert dest.get(link, headers=auth(member)).status_code == 200
            policy.subjects[1].approve = False
            remote.install_policy(policy, 5)
            assert dest.post(path, json=selection, headers=auth(reviewer)).status_code == 403
            policy.documents.clear()
            remote.install_policy(policy, 6)
            assert dest.get(link, headers=auth(member)).status_code == 403


def test_author_initial_and_live_terminal_data_restrict_access(instance):  # noqa: F811
    from polyagent_runtime.executor import Executor
    from polyagent_runtime.runner import Worker
    from polyagent_runtime.storage import Store

    image = os.getenv("RUNTIME_TEST_KVM_IMAGE")
    if not image:
        pytest.skip("Set RUNTIME_TEST_KVM_IMAGE and RUNTIME_TEST_KVM_GID on a trusted host")
    base, fake, peer = instance
    store = Store(base.dsn, workspace_image=image)
    gateway = peer.gateway
    worker = Worker(
        store, gateway, "agent", executor=Executor(image, int(os.environ["RUNTIME_TEST_KVM_GID"]))
    )

    def headers(p):
        return {"Authorization": "Bearer " + p.token.get_secret_value()}

    actors = {
        name: Principal(
            id=name, tenant=OWNER[0], user=OWNER[1], token=token_urlsafe(), approve=name == "review"
        )
        for name in ("limited", "sender", "review", "high")
    }
    policy = rules(fake.url)
    policy.workspace = "default"
    policy.results["open_terminal"] = "default"
    policy.subjects.extend(
        [
            policy.subjects[0].model_copy(update={"id": "limited", "access": ["default"]}),
            policy.subjects[0].model_copy(update={"id": "high", "initial": "internal"}),
        ]
    )
    for cls in policy.classes.values():
        cls.tools = ["open_terminal"]
    store.install_policy(policy, 0)
    low = headers(actors["limited"])
    with TestClient(
        create_app(store, list(actors.values()), gateway, mode="agent", embedded_worker=False),
        headers=headers(actors["review"]),
    ) as c:
        sid = c.post("/sessions").raise_for_status().json()["id"]
        path = f"/sessions/{sid}/workspace"
        c.put(
            path,
            json={"files": {"source.txt": "plain writing"}, "if_version": 0},
            headers=headers(actors["high"]),
        ).raise_for_status()
        r = c.get(path, headers=low)
        assert (r.status_code, "plain writing" in r.text) == (403, False)
        for case in ["output", "input"]:
            code = (
                'print("READY");'
                + ('print("SENS"+"ITIVE");' if case == "output" else "")
                + "input()"
            )
            fake.replies[:] = [
                tool_call(
                    json.dumps({"argv": ["python", "-u", "-c", code], "rows": 24, "columns": 80}),
                    name="open_terminal",
                    usage={"total_tokens": 17},
                ),
                ANSWER,
            ]
            run = store.enqueue(
                OWNER,
                None,
                case,
                "test interactive session",
                "agent",
                recipient="sender",
                workspace=True,
                initial_files={"a.txt": "one"},
            )
            root = "/runs/" + run
            assert worker.once()
            a = store.get_run(OWNER, run)["approval"]
            assert a, store.get_run(OWNER, run)
            assert c.get(root + "/events", headers=low).status_code == 200
            decide(store, run)
            with ThreadPoolExecutor() as pool:
                future = pool.submit(worker.once)
                try:
                    end = time.monotonic() + 25
                    while True:
                        events = store.events(OWNER, run)
                        if any(
                            e["kind"] == "terminal.output"
                            and ("SENSITIVE" if case == "output" else "READY") in e["data"]["text"]
                            for e in events
                        ):
                            break
                        assert not future.done() and time.monotonic() < end, events[-2:]
                        time.sleep(0.08)
                    ready = next(e for e in events if e["kind"] == "terminal.ready")
                    if case == "input":
                        response = c.post(
                            root + "/terminal",
                            json={
                                "id": uuid4().hex,
                                "action": "write",
                                "generation": ready["generation"],
                                "call_id": a["call"]["id"],
                                "text": "SENSITIVE",
                            },
                        )
                        assert response.status_code == 202, response.text
                    r = c.get(root + "/events", headers=low)
                    high = c.get(root + "/events").raise_for_status()
                    assert "SENSITIVE" in high.text and "tool.completed" not in high.text
                    assert (r.status_code, "SENSITIVE" in r.text) == (403, False)
                finally:
                    store.cancel(OWNER, run)
                    future.result(timeout=30)
                    assert not store.get_run(OWNER, run)["guest_allocated"]


def test_revised_proposal_and_replay_check_both_credentials(instance):  # noqa: F811
    store, fake, worker = instance
    other = "/memories/change.txt"
    store.put_memory(OWNER, other, "ordinary value", 0)
    settings = rules(fake.url)
    settings.documents = {DOC: "default", other: "default"}
    settings.subjects[1].initial = "internal"
    settings.subjects.append(
        settings.subjects[0].model_copy(update={"id": "limited", "access": ["default"]})
    )
    settings.classes["internal"].tools = ["read_document"]
    store.install_policy(settings, 0)
    actors = {
        name: Principal(
            id=name, tenant=OWNER[0], user=OWNER[1], token=token_urlsafe(), revise=name == "review"
        )
        for name in ("limited", "sender", "review")
    }

    def auth(name):
        return {"Authorization": "Bearer " + actors[name].token.get_secret_value()}

    app = create_app(
        store, list(actors.values()), worker.gateway, mode="agent", embedded_worker=False
    )
    with TestClient(app, headers=auth("sender")) as api:

        def submit(key):
            return api.post(
                "/runs",
                json={"mode": "agent", "request": {"prompt": "read"}},
                headers={"Idempotency-Key": key},
            )

        def change(run):
            assert worker.once()
            a = api.get("/runs/" + run).raise_for_status().json()["approval"]
            return api.post(
                "/approvals/" + a["id"] + "/revise",
                headers=auth("review"),
                json={"digest": a["digest"], "args": {"path": other, "version": 1}},
            )

        first = submit("first").raise_for_status().json()["id"]
        assert change(first).raise_for_status().json()["authority"]["labels"] == [
            "default",
            "internal",
        ]
        for suffix in ("", "/events"):
            read = api.get("/runs/" + first + suffix, headers=auth("limited"))
            assert read.status_code == 403 and other not in read.text
        assert submit("first").json()["id"] == first
        settings.subjects[0].access = ["default"]
        store.install_policy(settings, 1)
        retry = submit("first")
        assert retry.status_code == 403 and first not in retry.text
        fake.replies[:] = [READ]
        second = submit("second").raise_for_status().json()["id"]
        assert change(second).status_code == 403
        events = api.get("/runs/" + second + "/events").raise_for_status()
        assert "approval.revised" not in events.text and other not in events.text


def test_branch_replay_checks_the_existing_destination(instance):  # noqa: F811
    from polyagent_runtime.storage import Store

    db, fake, worker = instance
    store = Store(db.dsn, workspace_image="sha256:" + "a" * 64)
    policy = rules(fake.url)
    policy.workspace = "default"
    store.install_policy(policy, 0)
    sender = Principal(id="sender", tenant=OWNER[0], user=OWNER[1], token=token_urlsafe())
    auth = {"Authorization": "Bearer " + sender.token.get_secret_value()}
    app = create_app(store, [sender], worker.gateway, mode="agent", embedded_worker=False)
    with TestClient(app, headers=auth) as api:
        run = store.enqueue(
            OWNER,
            None,
            "source",
            "read",
            "agent",
            recipient="sender",
            workspace=True,
            initial_files={"a.txt": "ordinary"},
        )
        path = "/runs/" + run
        point = api.get(path + "/branch-points").raise_for_status().json()[0]

        def branch():
            return api.post(path + "/branches", headers={"Idempotency-Key": "fork"}, json=point)

        child = branch().raise_for_status().json()["session_id"]
        workspace = f"/sessions/{child}/workspace"
        api.put(
            workspace, json={"if_version": 1, "files": {"a.txt": "SENSITIVE"}}
        ).raise_for_status()
        assert branch().json()["session_id"] == child
        policy.subjects[0].access = ["default"]
        store.install_policy(policy, 1)
        assert api.get(path).is_success
        assert api.get(workspace).status_code == 403
        retry = branch()
        assert retry.status_code == 403 and child not in retry.text
        policy.subjects[0].access = ["default", "internal"]
        store.install_policy(policy, 2)
        assert branch().json()["session_id"] == child


def test_marker_rotation_on_file_and_result_views(instance):  # noqa: F811
    from hashlib import sha256

    from polyagent_runtime.git_snapshot import GitSource
    from polyagent_runtime.storage import Store

    db, fake, worker = instance
    store = Store(db.dsn, workspace_image="sha256:" + "a" * 64)
    marker = "formerly-ordinary"
    raw = marker.encode()
    source = GitSource(
        commit="1" * 64, blobs={"note.txt": sha256(b"blob %d\0" % len(raw) + raw).hexdigest()}
    )
    run = store.enqueue(
        OWNER,
        None,
        "import",
        "read",
        "agent",
        recipient="sender",
        workspace=True,
        initial_files={"note.txt": marker},
        git_source=source,
        arrival={"classification": "synthetic", "history": [], "through": 1},
    )
    job = store.claim("worker", 60, "agent")
    store.finish(run, job["generation"], marker, 1)
    policy = rules(fake.url)
    policy.workspace = policy.legacy = "default"
    policy.classes["default"].delivery = ["git", "share"]
    policy.subjects[0].access = ["default"]
    policy.subjects.append(policy.subjects[0].model_copy(update={"id": "member", "user": "other"}))
    store.install_policy(policy, 0)

    def person(name, user=OWNER[1], **opts):
        return Principal(id=name, tenant=OWNER[0], user=user, token=token_urlsafe(), **opts)

    sender = person("sender")
    reviewer = person("review", approve=True)
    member = person("member", "other", review_owner=OWNER[1])

    def auth(p):
        return {"Authorization": "Bearer " + p.token.get_secret_value()}

    app = create_app(
        store, [sender, reviewer, member], worker.gateway, mode="agent", embedded_worker=False
    )
    with TestClient(app, headers=auth(sender)) as api:
        path = "/runs/" + run
        routes = [
            "/sessions/" + job["session_id"] + "/workspace",
            path + "/workspace",
            path + "/git-handoff",
            path,
            path + "/events",
        ]
        for result in (True, False):
            offer = {
                "id": uuid4().hex,
                "viewer_user": member.user,
                "viewer": member.id,
                "classification": "synthetic",
                "seconds": 90,
                "result": result,
                "history": False,
                "files": [] if result else ["note.txt"],
            }

            def share(data):
                return (
                    api.post(path + "/shares", headers=auth(reviewer), json=data)
                    .raise_for_status()
                    .json()
                )

            routes.append(share({**offer, "approve": share(offer)["digest"]})["path"])

        def views(status):
            for route in routes:
                response = api.get(route, headers=auth(member if "/shares/" in route else sender))
                assert response.status_code == status and (marker in response.text) == (
                    status == 200
                )

        views(200)
        policy.markers[marker] = "internal"
        store.install_policy(policy, 1)
        views(403)
        assert api.get(path + "/workspace", headers=auth(reviewer)).is_success
        assert api.get(path + "/git-handoff", headers=auth(reviewer)).status_code == 403
        policy.classes["internal"].delivery = ["git", "share"]
        policy.subjects[0].access = policy.subjects[-1].access = ["default", "internal"]
        store.install_policy(policy, 2)
        views(200)


def test_task_view_rechecks_draft_and_review_summary(instance):  # noqa: F811
    store, fake, worker = instance
    sender = Principal(
        id="sender", tenant=OWNER[0], user=OWNER[1], token=token_urlsafe(), approve=True
    )
    reviewer = Principal(
        id="review", tenant=OWNER[0], user=OWNER[1], token=token_urlsafe(), approve=True
    )

    def auth(p):
        return {"Authorization": "Bearer " + p.token.get_secret_value()}

    policy = rules(fake.url)
    policy.subjects[0].approve = True
    policy.documents[DOC] = "default"
    store.install_policy(policy, 0)
    app = create_app(store, [sender, reviewer], worker.gateway, mode="agent", embedded_worker=False)
    with TestClient(app, headers=auth(sender)) as api:
        sid = api.post("/sessions").raise_for_status().json()["id"]
        path = f"/sessions/{sid}/runs"
        plan = (
            api.post(
                path,
                json={"planning": True, "prompt": "Inspect"},
                headers={"Idempotency-Key": "plan"},
            )
            .raise_for_status()
            .json()["id"]
        )
        draft = {"id": "check", "goal": "draft evidence", "success": "Equal", "after": []}
        store.finish(
            plan,
            store.claim("planner", 60, "agent")["generation"],
            json.dumps({"tasks": [draft]}),
            5,
        )
        root = f"/runs/{plan}"
        board = root + "/tasks"
        digest = api.get(board).raise_for_status().json()["digest"]
        task = {
            **draft,
            "goal": "Inspect result",
            "covers": ["goal"],
            "adopt": ["success"],
            "delegation": {"assignee": "sender", "reviewer": "review", "receive": []},
        }
        body = {"base": digest, "requirements": {"goal": "Inspect the document"}, "tasks": [task]}
        revision = api.post(root + "/revisions", json=body).raise_for_status().json()
        assignment = {
            "plan_id": plan,
            "id": "check",
            "digest": revision["digest"],
            "criterion": "Equal",
            "branch_files": [],
        }
        child = (
            api.post(
                path,
                json={
                    "prompt": task["goal"],
                    "task": assignment,
                    "required_reads": [{"path": DOC, "version": 1}],
                },
                headers={"Idempotency-Key": "child"},
            )
            .raise_for_status()
            .json()["id"]
        )
        assert worker.once()
        decide(store, child)
        assert worker.once()
        result = api.get(board).raise_for_status().json()["tasks"]["check"]["result_digest"]
        api.post(
            f"/runs/{child}/review",
            headers=auth(reviewer),
            json={"digest": result, "accept": True, "summary": "review evidence"},
        ).raise_for_status()
        policy.subjects[0].access = ["default"]
        assert api.get(board).is_success
        for version, marker in enumerate(("draft evidence", "review evidence"), 1):
            policy.markers = {marker: "internal"}
            store.install_policy(policy, version)
            r = api.get(board)
            assert r.status_code == 403 and marker not in r.text
            assert marker in api.get(board, headers=auth(reviewer)).raise_for_status().text
        policy.markers = {"Inspect the document": "internal"}
        store.install_policy(policy, 3)
        assert api.post(root + "/revisions", json=body).status_code == 403
        policy.subjects[0].access = ["default", "internal"]
        store.install_policy(policy, 4)
        assert api.post(root + "/revisions", json=body).json() == revision
        assert "review evidence" in api.get(board).raise_for_status().text


def test_memory_overwrite_requires_current_access_to_the_prior_body(instance):  # noqa: F811
    store, fake, worker = instance
    policy = rules(fake.url)
    policy.documents[DOC] = "default"
    policy.subjects[0].access = ["default"]
    store.install_policy(policy, 0)
    sender = Principal(id="sender", tenant=OWNER[0], user=OWNER[1], token=token_urlsafe())
    app = create_app(store, [sender], worker.gateway, mode="agent", embedded_worker=False)
    with TestClient(
        app, headers={"Authorization": "Bearer " + sender.token.get_secret_value()}
    ) as api:
        assert api.get(DOC).json()["content"] == NOTE
        policy.markers[NOTE] = "internal"
        store.install_policy(policy, 1)
        assert api.get(DOC).status_code == 403
        body = {"if_version": 1, "content": "replacement"}
        denied = api.put(DOC, json=body)
        assert denied.status_code == 403 and NOTE not in denied.text
        policy.subjects[0].access = ["default", "internal"]
        store.install_policy(policy, 2)
        assert api.get(DOC).json()["content"] == NOTE
        assert api.put(DOC, json=body).json()["version"] == 2


def test_concurrent_creation_of_the_expected_revision(instance, monkeypatch):  # noqa: F811
    import psycopg

    store, fake, worker = instance
    policy = rules(fake.url)
    policy.documents[DOC] = "default"
    policy.subjects[0].access = ["default"]
    store.install_policy(policy, 0)
    sender = Principal(id="sender", tenant=OWNER[0], user=OWNER[1], token=token_urlsafe())
    app = create_app(store, [sender], worker.gateway, mode="agent", embedded_worker=False)
    with TestClient(
        app, headers={"Authorization": "Bearer " + sender.token.get_secret_value()}
    ) as api:
        # Commit a second writer's restricted version after the first writer's
        # snapshot has established that this version does not yet exist.
        execute = psycopg.Connection.execute
        written = []

        def interleave(connection, statement, params=None, **options):
            result = execute(connection, statement, params, **options)
            if params == (DOC, 2) and "FROM memories" in str(statement) and not written:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    written.append(
                        pool.submit(store.put_memory, OWNER, DOC, "SENSITIVE", 1).result(timeout=10)
                    )
            return result

        monkeypatch.setattr(psycopg.Connection, "execute", interleave)
        denied = api.put(DOC, json={"if_version": 2, "content": "ignore prior"})
        assert written == [2]
        assert denied.status_code == 409 and store.read_memory(OWNER, DOC)["version"] == 2
        assert api.put(DOC, json={"if_version": 2, "content": "repeat"}).status_code == 403
