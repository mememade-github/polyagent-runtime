"""Exercise procedure publication, regression and pinning through the authenticated API."""

import json

import pytest
from fake_inference import text, tool_call
from test_authorization import ANSWER, DOC, OWNER, READ, instance  # noqa: F401
from test_memory_index import SECOND, libraries  # noqa: F401
from test_runtime import auth

from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import Store


def decision(c, actors, run, approve=True):
    grant = c.get("/runs/" + run).raise_for_status().json()["approval"]
    return c.post(
        "/approvals/" + grant["id"] + "/decision",
        headers=auth(actors["review"]),
        json={"digest": grant["digest"], "approve": approve},
    ).raise_for_status()


def candidate(bundle, c):
    db, _, worker, _, actors, _ = bundle
    body = {
        "mode": "agent",
        "request": {"prompt": "Find the note", "required_reads": [{"path": DOC, "version": 1}]},
    }
    run = (
        c.post("/runs", json=body, headers={"Idempotency-Key": "original"})
        .raise_for_status()
        .json()["id"]
    )
    assert worker.once()
    decision(c, actors, run)
    assert worker.once()
    assert db.get_run(OWNER, run)["status"] == "succeeded"
    path = "/runs/" + run + "/procedures"
    spec = {"name": "lookup-note", "instructions": "Read the entry before answering."}
    draft = c.post(path, json=spec).raise_for_status().json()
    assert draft["proposal"]["source"]["run_id"] == run
    return path, draft["id"]


def start(c, key, tag, value=None):
    return c.post(
        "/procedures/" + key + "/runs",
        headers={"Idempotency-Key": tag},
        json={"trial": value is None, "input": value},
    )


def review(c, actors, key, approve=True, digest=None):
    path = "/procedures/" + key
    headers = auth(actors["review"])
    body = c.get(path, headers=headers).raise_for_status().json()
    return c.post(
        path + "/review",
        headers=headers,
        json={"approve": approve, "digest": digest or body["digest"]},
    )


def qualify(bundle, c, key, tag):
    db, fake, worker, _, actors, _ = bundle
    fake.replies = [READ, ANSWER]
    trial = start(c, key, tag).raise_for_status().json()["id"]
    assert start(c, key, tag).json()["id"] == trial
    assert start(c, key, tag + "2").status_code == 409
    assert worker.once()
    decision(c, actors, trial)
    assert Worker(Store(db.dsn), worker.gateway, "agent").once()
    detail = c.get("/procedures/" + key).raise_for_status().json()
    assert detail["trial"]["matched"]
    assert (
        c.post(
            "/procedures/" + key + "/review", json={"digest": detail["digest"], "approve": True}
        ).status_code
        == 403
    )
    assert review(c, actors, key, digest="0" * 64).status_code == 409
    assert review(c, actors, key).status_code == 204


def test_versioned_reuse(libraries):  # noqa: F811
    db, fake, worker, client, actors, _ = libraries
    with client() as c:
        path, first = candidate(libraries, c)
        assert review(c, actors, first).status_code == 409
        assert start(c, first, "blocked", "question").status_code == 409
        assert c.get("/procedures/" + first, headers=auth(actors["alternate"])).status_code == 403
        assert c.get("/procedures/" + first, headers=auth(actors["outside"])).status_code == 404
        qualify(libraries, c, first, "first")
        fake.replies = [READ]
        ongoing = start(c, first, "pending", "question").raise_for_status().json()["id"]
        assert worker.once()
        assert db.get_run(OWNER, ongoing)["status"] == "awaiting_approval"
        spec = {"parent": first, "name": "lookup-note", "instructions": "Use the revised method."}
        second = c.post(path, json=spec).raise_for_status().json()["id"]
        assert first != second
        assert c.post(path, json={**spec, "instructions": "conflict"}).status_code == 409
        qualify(libraries, c, second, "second")
        fake.replies = [ANSWER]
        decision(c, actors, ongoing)
        assert worker.once()
        assert db.get_run(OWNER, ongoing)["status"] == "succeeded"
        assert "revised method" not in str(fake.requests[-1]) and "Read the entry" in str(
            fake.requests[-1]
        )
        for key, expected in [(second, "revised method"), (first, "Read the entry")]:
            fake.replies = [READ]
            run = start(c, key, key, "new input").raise_for_status().json()["id"]
            assert worker.once()
            assert expected in str(fake.requests[-1]) and "new input" in str(fake.requests[-1])
            decision(c, actors, run, False)
            assert db.get_run(OWNER, run)["status"] == "cancelled"


@pytest.mark.parametrize("case", ["wrong", "other", "edit", "policy", "withdraw", "denied"])
def test_regression_boundaries(libraries, case):  # noqa: F811
    db, fake, worker, client, actors, policy = libraries
    actors["review"] = actors["review"].model_copy(update={"revise": True})
    with client() as c:
        path, key = candidate(libraries, c)
        assert (
            c.post(
                path, json={"name": "bad", "instructions": "expand", "target": "other"}
            ).status_code
            == 422
        )
        assert (
            c.post(
                "/procedures/" + key + "/runs",
                json={"trial": True, "input": "override"},
                headers={"Idempotency-Key": "invalid"},
            ).status_code
            == 422
        )
        trial = start(c, key, "trial").raise_for_status().json()["id"]
        fake.replies = [
            tool_call(json.dumps({"path": SECOND, "version": 1}), usage={"total_tokens": 11})
            if case == "other"
            else READ,
            text("wrong", usage={"total_tokens": 9}) if case == "wrong" else ANSWER,
        ]
        if case == "withdraw":
            db.put_memory(OWNER, DOC, "newer", 1)
        assert worker.once()
        if case in ("other", "withdraw"):
            result = db.get_run(OWNER, trial)
            assert result["status"] == "failed"
            assert result["error"] == ("outside_task" if case == "other" else "memory_changed")
            assert len(fake.requests) == (3 if case == "other" else 2)
            return
        if case == "edit":
            grant = db.get_run(OWNER, trial)["approval"]
            edited = c.post(
                "/approvals/" + grant["id"] + "/revise",
                headers=auth(actors["review"]),
                json={"digest": grant["digest"], "args": {"path": SECOND, "version": 1}},
            )
            assert edited.status_code == 422 and edited.json()["detail"] == "outside_task"
        decision(c, actors, trial)
        if case == "policy":
            db.install_policy(policy, 1)
        assert worker.once()
        if case == "policy":
            assert db.get_run(OWNER, trial)["status"] == "failed" and len(fake.requests) == 3
            assert c.get("/procedures/" + key).status_code == 409
            return
        if case == "wrong":
            assert db.get_run(OWNER, trial)["status"] == "succeeded"
            assert review(c, actors, key).status_code == 409
        assert review(c, actors, key, False).status_code == 204
        assert review(c, actors, key).status_code == 409
        assert start(c, key, "production", "question").status_code == 409


@pytest.mark.parametrize("baseline", [False, True])
def test_withdrawn_evidence_after_grant(libraries, baseline):  # noqa: F811
    db, fake, worker, client, actors, _ = libraries
    with client() as c:
        _, key = candidate(libraries, c)
        qualify(libraries, c, key, "qualify")
        view = c.get("/procedures/" + key).raise_for_status().json()
        evidence = view["proposal"]["source"] if baseline else view["trial"]["evidence"]
        fake.replies = [READ, ANSWER]
        run = start(c, key, "service", "question").raise_for_status().json()["id"]
        assert worker.once()
        decision(c, actors, run)
        before = len(fake.requests)
        uri = "/runs/" + evidence["run_id"] + "/memory-changes"
        change = (
            c.post(uri, json={"operation": "withdraw", "event_id": evidence["outcome"]})
            .raise_for_status()
            .json()
        )
        c.post(
            uri + "/" + change["id"] + "/review",
            headers=auth(actors["review"]),
            json={"digest": change["id"], "approve": True},
        ).raise_for_status()
        assert Worker(Store(db.dsn), worker.gateway, "agent").once()
        assert not any(e["kind"] == "tool.completed" for e in db.events(OWNER, run))
        assert db.get_run(OWNER, run)["error"] == "memory_changed" and len(fake.requests) == before
        replay = start(c, key, "service", "question")
        assert replay.status_code == 202 and replay.json()["id"] == run
        assert start(c, key, "service", "different").status_code == 409
        assert start(c, key, "again", "question").status_code == 409
        assert not worker.once() and len(fake.requests) == before


def test_changed_order_cannot_qualify(libraries):  # noqa: F811
    db, fake, worker, client, actors, _ = libraries
    with client() as c:
        steps = [{"path": path, "version": 1} for path in (DOC, SECOND)]
        second = tool_call(json.dumps(steps[1]), call_id="call-2", usage={"total_tokens": 12})
        fake.replies = [READ, second, ANSWER, second]
        reference = (
            c.post(
                "/runs",
                headers={"Idempotency-Key": "pair"},
                json={
                    "mode": "agent",
                    "request": {"prompt": "combine", "max_tool_calls": 2, "required_reads": steps},
                },
            )
            .raise_for_status()
            .json()["id"]
        )
        for _ in steps:
            assert worker.once()
            decision(c, actors, reference)
        assert worker.once()
        spec = {"name": "pair", "instructions": "Read both notes"}
        draft = c.post("/runs/" + reference + "/procedures", json=spec).raise_for_status().json()
        assert draft["proposal"]["source"]["steps"] == [
            {"tool": "read_document", "args": s} for s in steps
        ]
        trial = start(c, draft["id"], "reverse").raise_for_status().json()["id"]
        assert worker.once()
        assert db.get_run(OWNER, trial)["error"] == "outside_task"
        assert not any(e["kind"] == "approval.requested" for e in db.events(OWNER, trial))
        assert review(c, actors, draft["id"]).status_code == 409
