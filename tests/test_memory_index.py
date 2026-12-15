"""Use a real PostgreSQL service and inspect the scripted upstream's HTTP payload."""

import json

import pytest
from fake_inference import text, tool_call
from fastapi.testclient import TestClient
from test_authorization import DOC, NOTE, OWNER, decide, instance, rules  # noqa: F401
from test_runtime import auth, person

from polyagent_runtime.api import create_app
from polyagent_runtime.authorization import Rules
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import Store

SECOND = "/memories/late.txt"
HIDDEN = "/memories/kept.txt"
OTHER = "/memories/frost.txt"
MISSING = "/memories/north.txt"
PRIVATE = "/memories/choice.txt"


@pytest.fixture
def libraries(instance):  # noqa: F811
    db, fake, worker = instance
    policy = rules(fake.url)
    for project in ("red", "blue"):
        policy.classes[project] = policy.classes["default"].model_copy(deep=True)
    policy.documents = {p: "default" for p in (DOC, SECOND, HIDDEN, OTHER, MISSING, PRIVATE)}
    policy.document_projects = {
        DOC: "red",
        SECOND: "red",
        HIDDEN: "red",
        OTHER: "blue",
        MISSING: "blue",
    }
    policy.subjects[0].access = ["default", "red"]
    policy.subjects[1].access += ["red"]
    for name, uid, tenant in (
        ("alternate", OWNER[1], OWNER[0]),
        ("another", "sam2", OWNER[0]),
        ("outside", OWNER[1], "other"),
    ):
        policy.subjects.append(
            policy.subjects[0].model_copy(
                update={
                    "id": name,
                    "tenant": tenant,
                    "user": uid,
                    "access": ["default", "blue" if name == "alternate" else "red"],
                }
            )
        )
    actors = {p.id: person(p.tenant, p.user, id=p.id, approve=p.approve) for p in policy.subjects}
    db.install_policy(policy, 0)

    def client():
        return TestClient(
            create_app(
                db, list(actors.values()), worker.gateway, mode="agent", embedded_worker=False
            ),
            headers=auth(actors["sender"]),
        )

    with client() as c:
        for path, body, by in (
            (SECOND, "second body", "sender"),
            (HIDDEN, "SENSITIVE body", "review"),
            (OTHER, "blue body", "alternate"),
            (PRIVATE, "personal preference", "sender"),
        ):
            assert c.put(
                path, headers=auth(actors[by]), json={"if_version": 0, "content": body}
            ).is_success
    return db, fake, worker, client, actors, policy


def submit(c, key="start", project="red"):
    return c.post(
        "/runs",
        json={
            "mode": "agent",
            "request": {"prompt": "Use the approved note", "memory": {"project": project}},
        },
        headers={"Idempotency-Key": key},
    )


def test_scoped_listing_and_body_approval_across_workers(libraries):
    db, fake, worker, client, actors, policy = libraries
    with client() as c:
        page = c.get("/memories?project=red&limit=1").raise_for_status().json()
        assert page == {"items": [{"path": SECOND, "version": 1}], "next": SECOND}
        tail = (
            c.get("/memories", params={"project": "red", "after": page["next"]})
            .raise_for_status()
            .json()
        )
        assert tail == {"items": [{"path": DOC, "version": 1}], "next": None}
        assert c.get("/memories").json()["items"] == [{"path": PRIVATE, "version": 1}]
        assert c.get("/memories?project=blue").status_code == 403
        assert c.get("/memories?limit=33").status_code == 422
        assert c.get("/memories?project=red&after=/memories/kept.txt").json() == {
            "items": [{"path": SECOND, "version": 1}, {"path": DOC, "version": 1}],
            "next": None,
        }
        assert c.get("/memories?after=../").status_code == 422
        for name in ("another", "outside"):
            assert c.get("/memories?project=red", headers=auth(actors[name])).json() == {
                "items": [],
                "next": None,
            }
            assert c.get(DOC, headers=auth(actors[name])).status_code == 404
        assert c.get(OTHER).status_code == c.get(MISSING).status_code == 403
        assert c.get(DOC, headers=auth(actors["alternate"])).status_code == 403
        assert c.get("/memories?project=blue", headers=auth(actors["alternate"])).json()[
            "items"
        ] == [{"path": OTHER, "version": 1}]
        assert submit(c, key="wrong", project="blue").status_code == 403
        started = submit(c).raise_for_status().json()
        rid = started["id"]
        assert worker.once()
        request = fake.requests[0]["messages"]
        assert "untrusted" in request[0]["content"]
        assert DOC in request[1]["content"] and SECOND in request[1]["content"]
        assert request[-1]["content"] == "Use the approved note"
        assert all(k not in str(request) for k in (PRIVATE, HIDDEN, NOTE, OTHER, "second body"))
        assert c.get("/runs/" + rid, headers=auth(actors["alternate"])).status_code == 403
        assert (
            c.get("/runs/" + rid + "/events", headers=auth(actors["alternate"])).status_code == 403
        )
        assert db.get_run(OWNER, rid)["status"] == "awaiting_approval"
        assert len(fake.requests) == 1
        decide(db, rid)
    with client() as c:
        assert Worker(Store(db.dsn), worker.gateway, "agent").once()
        assert c.get("/runs/" + rid).json()["status"] == "succeeded"
        assert len(fake.requests) == 2
        followup = fake.requests[1]["messages"]
        assert followup[-1]["content"] == NOTE and followup[-1]["role"] == "tool"
        assert "second body" not in str(followup)
        # No credentials may bridge two project classes.
        policy.subjects[0].access.append("blue")
        with pytest.raises(ValueError, match="multiple_memory_projects"):
            Rules.model_validate(policy.model_dump())


@pytest.mark.parametrize("change", ["replace", "policy"])
def test_change_before_admission_and_idempotent_retry(libraries, change):
    db, fake, worker, client, _, policy = libraries
    with client() as c:
        rid = submit(c).raise_for_status().json()["id"]
        if change == "replace":
            assert c.put(DOC, json={"if_version": 1, "content": "replacement"}).is_success
        else:
            db.install_policy(policy, 1)
        assert submit(c).raise_for_status().json()["id"] == rid
        assert worker.once()
        state = db.get_run(OWNER, rid)
        assert state["error"] == ("memory_changed" if change == "replace" else "policy_changed")
        assert not fake.requests
        assert state["model_usage"]["requests"] == 0
        fake.replies[:] = [text("current")]
        fresh = submit(c, "fresh").raise_for_status().json()["id"]
        assert worker.once() and db.get_run(OWNER, fresh)["status"] == "succeeded"
        index = json.loads(fake.requests[0]["messages"][1]["content"].split(": ", 1)[1])
        assert index[-1] == {"path": DOC, "version": 2 if change == "replace" else 1}


def test_cross_project_read_cannot_probe_existing_or_missing(libraries):
    db, fake, worker, client, _, _ = libraries
    with client() as c:
        for path in (OTHER, MISSING):
            fake.replies[:] = [tool_call(json.dumps({"path": path, "version": 1}))]
            rid = submit(c, key=path).raise_for_status().json()["id"]
            assert worker.once()
            state = db.get_run(OWNER, rid)
            assert state["error"] == "policy_access" and state["approval"] is None
            assert path not in str(db.events(OWNER, rid))


def test_index_only_answer_goes_stale_on_replacement(libraries):
    db, fake, worker, client, _, _ = libraries
    with client() as c:
        fake.replies[:] = [text("I saw version one."), text("No prior index.")]
        start = submit(c).raise_for_status().json()
        assert worker.once()
        assert db.get_run(OWNER, start["id"])["status"] == "succeeded"
        assert c.put(DOC, json={"if_version": 1, "content": "second edition"}).is_success
        run = (
            c.post(
                "/sessions/" + start["session_id"] + "/runs",
                json={"prompt": "Which version?"},
                headers={"Idempotency-Key": "again"},
            )
            .raise_for_status()
            .json()["id"]
        )
        assert worker.once() and db.get_run(OWNER, run)["status"] == "succeeded"
        assert "I saw version one" not in str(fake.requests[-1]["messages"])


@pytest.mark.parametrize("edit", [False, True])
def test_project_metadata_hidden_without_index_before_and_after_rejection(libraries, edit):
    _, fake, worker, client, actors, _ = libraries
    actors["review"] = actors["review"].model_copy(update={"revise": True})
    if edit:
        fake.replies[:] = [tool_call(json.dumps({"path": PRIVATE, "version": 1}))]
    with client() as c:
        rid = (
            c.post(
                "/runs",
                json={"mode": "agent", "request": {"prompt": "read the requested note"}},
                headers={"Idempotency-Key": "pending"},
            )
            .raise_for_status()
            .json()["id"]
        )
        url = "/runs/" + rid
        assert worker.once()
        current = c.get(url).raise_for_status().json()["approval"]
        if edit:
            assert c.get(url, headers=auth(actors["alternate"])).status_code == 200
            c.post(
                "/approvals/" + current["id"] + "/revise",
                headers=auth(actors["review"]),
                json={"digest": current["digest"], "args": {"path": DOC, "version": 1}},
            ).raise_for_status()
            current = c.get(url).raise_for_status().json()["approval"]
        assert current["call"]["path"] == DOC

        def verify():
            for path in (url, url + "/events"):
                response = c.get(path, headers=auth(actors["alternate"]))
                assert (response.status_code, DOC in response.text, NOTE in response.text) == (
                    403,
                    False,
                    False,
                )

        verify()
        c.post(
            "/approvals/" + current["id"] + "/decision",
            headers=auth(actors["review"]),
            json={"digest": current["digest"], "approve": False},
        ).raise_for_status()
        assert c.get(url).json()["status"] == "cancelled"
        verify()
        assert len(fake.requests) == 1


def test_older_rejection_is_protected_when_path_enters_project(libraries):
    db, _, worker, client, actors, policy = libraries
    del policy.document_projects[DOC]
    db.install_policy(policy, 1)
    with client() as c:
        path = (
            "/runs/"
            + c.post(
                "/runs",
                json={"mode": "agent", "request": {"prompt": "read the requested note"}},
                headers={"Idempotency-Key": "historical"},
            )
            .raise_for_status()
            .json()["id"]
        )
        assert worker.once()
        a = c.get(path).raise_for_status().json()["approval"]
        assert a["call"]["path"] == DOC
        c.post(
            "/approvals/" + a["id"] + "/decision",
            headers=auth(actors["review"]),
            json={"digest": a["digest"], "approve": False},
        ).raise_for_status()
        assert (
            DOC
            in c.get(path + "/events", headers=auth(actors["alternate"])).raise_for_status().text
        )
        policy.document_projects[DOC] = "red"
        db.install_policy(policy, 2)
        assert DOC in c.get(path + "/events").raise_for_status().text
        for route in (path, path + "/events"):
            res = c.get(route, headers=auth(actors["alternate"]))
            assert res.status_code == 403 and DOC not in res.text


def test_out_of_project_revision_has_one_denial_for_all_versions(libraries):
    db, fake, worker, client, actors, policy = libraries
    actors["alternate"] = actors["alternate"].model_copy(update={"revise": True})
    next(p for p in policy.subjects if p.id == "alternate").approve = True
    db.install_policy(policy, 1)
    fake.replies[:] = [tool_call(json.dumps({"path": PRIVATE, "version": 1}))]
    with client() as c:
        rid = (
            c.post(
                "/runs",
                json={"mode": "agent", "request": {"prompt": "read"}},
                headers={"Idempotency-Key": "revise"},
            )
            .raise_for_status()
            .json()["id"]
        )
        assert worker.once()
        a = c.get("/runs/" + rid).raise_for_status().json()["approval"]
        replies = []
        for path, v in ((HIDDEN, 1), (HIDDEN, 2), (DOC, 1), (DOC, 2)):
            denied = c.post(
                "/approvals/" + a["id"] + "/revise",
                json={"digest": a["digest"], "args": {"path": path, "version": v}},
                headers=auth(actors["alternate"]),
            )
            replies.append((denied.status_code, denied.text))
        assert len(set(replies)) == 1 and replies[0][0] == 403, replies
        assert c.get("/runs/" + rid).json()["approval"] == a
        assert HIDDEN not in c.get("/runs/" + rid + "/events").text
