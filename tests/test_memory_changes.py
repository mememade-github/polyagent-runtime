"""Exercise review and revision conflicts through the API with persistent storage."""

import json
from concurrent.futures import ThreadPoolExecutor

from fake_inference import text, tool_call
from test_authorization import DOC, OWNER, decide, instance, submit  # noqa: F401
from test_memory_index import HIDDEN, MISSING, OTHER, PRIVATE, SECOND, libraries  # noqa: F401
from test_runtime import auth

NEW = "/memories/new.txt"
RENAMED = "/memories/moved.txt"


def source(bundle, c, key="initial", answer="Reviewed observation"):
    db, fake, worker, _, _, _ = bundle
    fake.replies[:] = [text(answer)]
    r = (
        c.post(
            "/runs",
            headers={"Idempotency-Key": key},
            json={"mode": "agent", "request": {"prompt": "report"}},
        )
        .raise_for_status()
        .json()
    )
    rid = r["id"]
    assert worker.once()
    event = db.events(OWNER, rid)[-1]
    assert event["kind"] == "run.succeeded", event
    return "/runs/" + rid + "/memory-changes", event["id"], event["session_id"]


def propose(c, src, operation, path=None, version=None, **extra):
    body = {"operation": operation, "event_id": src[1], **extra}
    if path:
        body.update(path=path, if_version=version)
    return c.post(src[0], json=body)


def review(c, actors, uri, approve=True, by="review", digest=None):
    return c.post(
        uri + "/review",
        json={"approve": approve, "digest": digest or uri.split("/")[-1]},
        headers=auth(actors[by]),
    )


def candidate(c, src, *args, **kwargs):
    change = propose(c, src, *args, **kwargs).raise_for_status().json()
    return src[0] + "/" + change["id"]


def prepare(bundle):
    db, _, _, _, _, policy = bundle
    for name in (NEW, RENAMED):
        policy.documents[name] = "default"
        policy.document_projects[name] = "red"
    assert db.install_policy(policy, 1) == 2


def test_review_and_withdrawal_across_sessions(libraries):  # noqa: F811
    db, _, _, client, actors, _ = libraries
    prepare(libraries)
    with client() as c:
        src = source(libraries, c)
        item = candidate(c, src, "create", NEW, 0)
        assert item == candidate(c, src, "create", NEW, 0)
        assert c.get(NEW).status_code == 404
        assert NEW not in c.get("/memories?project=red").text
        proposal = c.get(item, headers=auth(actors["review"])).raise_for_status().json()
        assert proposal["reviewer"] is None and proposal["proposal"]["author"] == "sender"
        assert proposal["proposal"]["changes"][0]["after"] == "Reviewed observation"
        assert proposal["proposal"]["session_id"] == src[2]
        assert c.get(item, headers=auth(actors["alternate"])).status_code == 403
        assert review(c, actors, item, by="sender").status_code == 403
        assert review(c, actors, item, digest="0" * 64).status_code == 409
        assert review(c, actors, item).status_code == 204
        assert review(c, actors, item).status_code == 204
        assert review(c, actors, item, False).status_code == 409
        assert c.get(item).json()["reviewer"] == "review"
        origin = c.get(NEW + "/origin").raise_for_status().json()
        assert origin["source_id"] == src[1] and origin["session_id"] == src[2]
        assert origin["author"] == "sender" and origin["reviewer"] == "review"
        assert item == "/runs/" + origin["run_id"] + "/memory-changes/" + origin["change_id"]
        assert c.get(NEW + "/origin", headers=auth(actors["alternate"])).status_code == 403
        assert c.get(SECOND + "/origin").json()["author"] == "sender"
        assert (
            c.post(
                src[0],
                headers=auth(actors["review"]),
                json={"operation": "withdraw", "event_id": src[1]},
            ).status_code
            == 403
        )
        assert c.get(NEW).json() == {"version": 1, "content": "Reviewed observation"}
        assert c.put(NEW, json={"content": "overwrite", "if_version": 1}).status_code == 409
        other = source(libraries, c, "other", "Independent answer")
        for op, path, version, fields in [
            ("insert", NEW, 1, {"text": "!", "offset": 8}),
            ("rename", NEW, 2, {"target": RENAMED}),
            ("replace", SECOND, 1, {}),
        ]:
            change = candidate(c, other, op, path, version, **fields)
            assert review(c, actors, change).status_code == 204
        assert c.get(NEW).status_code == 404
        assert c.get(NEW + "/origin").status_code == 404
        assert c.get(RENAMED).json() == {"version": 1, "content": "Reviewed! observation"}
        assert review(c, actors, candidate(c, src, "replace", DOC, 1)).status_code == 204
        stale = candidate(c, src, "replace", PRIVATE, 1)
        batch = candidate(c, src, "withdraw")
        edits = c.get(batch).json()["proposal"]["changes"]
        assert {row["path"] for row in edits} == {RENAMED, DOC}
    with client() as c:
        assert review(c, actors, batch).status_code == 204
        assert review(c, actors, batch).status_code == 204
        assert c.get(RENAMED).status_code == c.get(DOC).status_code == 404
        assert c.get("/memories?project=red").json()["items"] == [{"path": SECOND, "version": 2}]
        assert c.get(SECOND).json()["content"] == "Independent answer"
        assert c.get(PRIVATE).json()["content"] == "personal preference"
        assert db.history(OWNER, src[2], "agent") == []
        assert db.history(OWNER, other[2], "agent")[-1]["content"] == "Independent answer"
        assert review(c, actors, stale).status_code == 409
        assert propose(c, src, "replace", PRIVATE, 1).status_code == 409
        assert propose(c, other, "create", NEW, 0).status_code == 409
        assert c.put(DOC, json={"if_version": 3, "content": "recovered"}).status_code == 409
        retired = candidate(c, other, "retire", SECOND, 2)
        assert review(c, actors, retired).status_code == 204
        assert c.get(SECOND).status_code == 404
        assert c.get("/memories?project=red").json()["items"] == []


def test_rejected_stale_and_concurrent_edits(libraries):  # noqa: F811
    db, _, _, client, actors, policy = libraries
    with client() as c:
        src = source(libraries, c)
        refused = candidate(c, src, "replace", SECOND, 1)
        assert review(c, actors, refused, False).status_code == 204
        assert review(c, actors, refused).status_code == 409
        assert c.get(SECOND).json()["content"] == "second body"
        changes = [candidate(c, src, "replace", SECOND, 1, text=value) for value in ("one", "two")]
        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(lambda uri: review(c, actors, uri).status_code, changes))
        assert sorted(statuses) == [204, 409]
        assert c.get(SECOND).json() == {
            "version": 2,
            "content": ["one", "two"][statuses.index(204)],
        }
        batch = candidate(c, src, "withdraw")
        assert review(c, actors, candidate(c, src, "replace", PRIVATE, 1)).status_code == 204
        assert review(c, actors, batch).status_code == 409
        assert c.get(SECOND).status_code == 200
        again = candidate(c, src, "withdraw")
        db.install_policy(policy, 1)
        assert review(c, actors, again).json()["detail"] == "policy_changed"
        assert c.get(PRIVATE).status_code == 200


def test_source_identity_and_unapproved_content(libraries):  # noqa: F811
    db, _, _, client, actors, _ = libraries
    with client() as c:
        src = source(libraries, c)
        other = source(libraries, c, "other")
        assert propose(c, (other[0], src[1]), "replace", DOC, 1).status_code == 404
        for actor in ("outside", "another"):
            r = c.post(
                src[0],
                headers=auth(actors[actor]),
                json={"operation": "withdraw", "event_id": src[1]},
            )
            assert r.status_code == 404
        wrong = db.events(OWNER, src[0].split("/")[2])[0]["id"]
        assert propose(c, (src[0], wrong), "withdraw").status_code == 404
        assert (
            propose(c, src, "insert", DOC, 1, text="password=synthetic", offset=0).status_code
            == 422
        )
        assert propose(c, src, "insert", DOC, 1, offset=8000).status_code == 422
        for path in (HIDDEN, OTHER, MISSING):
            assert propose(c, src, "replace", path, 1).status_code == 403
        assert propose(c, src, "rename", DOC, 1, target=PRIVATE).status_code == 403
        assert propose(c, src, "rename", DOC, 1, target=SECOND).status_code == 409
        assert propose(c, src, "replace", SECOND, 1, text="SENSITIVE").status_code == 403
        assert propose(c, src, "replace", SECOND, 1, text="x\0y").status_code == 422


def test_withdraw_between_receipt_and_model_request(libraries, monkeypatch):  # noqa: F811
    db, fake, worker, client, actors, _ = libraries
    with client() as c:
        src = source(libraries, c)
        assert review(c, actors, candidate(c, src, "replace", DOC, 1)).status_code == 204
        batch = candidate(c, src, "withdraw")
        fake.replies[:] = [tool_call(json.dumps({"path": DOC, "version": 2})), text("unexpected")]
        rid = submit(db, key="read")
        assert worker.once()
        decide(db, rid)
        start = db.begin_model

        def withdraw(*args, **kwargs):
            assert "Reviewed observation" in str(args[3])
            assert review(c, actors, batch).status_code == 204
            return start(*args, **kwargs)

        monkeypatch.setattr(db, "begin_model", withdraw)
        assert worker.once()
        assert db.get_run(OWNER, rid)["error"] == "memory_changed"
        assert len(fake.requests) == 2
        assert "Reviewed observation" not in str(fake.requests)


def test_answer_based_on_a_document_carries_its_sources(libraries):  # noqa: F811
    db, fake, worker, client, actors, _ = libraries
    with client() as c:
        src = source(libraries, c)
        assert review(c, actors, candidate(c, src, "replace", DOC, 1)).status_code == 204
        fake.replies[:] = [
            tool_call(json.dumps({"path": DOC, "version": 2})),
            text("Derived answer"),
        ]
        rid = submit(db, key="read")
        assert worker.once()
        decide(db, rid)
        assert worker.once()
        assert "Reviewed observation" in str(fake.requests[-1])
        answer = db.events(OWNER, rid)[-1]
        assert answer["kind"] == "run.succeeded"
        derived = ("/runs/" + rid + "/memory-changes", answer["id"])
        assert review(c, actors, candidate(c, derived, "replace", SECOND, 1)).status_code == 204
        late = candidate(c, derived, "replace", PRIVATE, 1)
        assert review(c, actors, candidate(c, src, "withdraw")).status_code == 204
        assert c.get(SECOND).status_code == 404
        assert review(c, actors, late).status_code == 409
        assert propose(c, derived, "replace", PRIVATE, 1).status_code == 409


def test_history_propagates_withdrawal_without_retiring_unrelated_heads(libraries):  # noqa: F811
    db, fake, worker, client, actors, _ = libraries
    with client() as c:
        src = source(libraries, c)
        fake.replies[:] = [text("based on previous answer")]
        rid = submit(db, session=src[2], key="continue")
        assert worker.once()
        assert "Reviewed observation" in str(fake.requests[-1])
        derived = ("/runs/" + rid + "/memory-changes", db.events(OWNER, rid)[-1]["id"])
        assert review(c, actors, candidate(c, derived, "replace", SECOND, 1)).status_code == 204
        assert review(c, actors, candidate(c, src, "withdraw")).status_code == 204
        assert c.get(SECOND).status_code == 404
        assert c.get(DOC).json()["version"] == 1
        assert propose(c, derived, "replace", PRIVATE, 1).status_code == 409


def test_index_reference_and_independent_head(libraries):  # noqa: F811
    db, fake, worker, client, actors, _ = libraries
    prepare(libraries)
    with client() as c:
        src = source(libraries, c)
        assert review(c, actors, candidate(c, src, "replace", DOC, 1)).status_code == 204
        for key, answer, path, version in [
            ("mention", f"Use {DOC} revision 2.", NEW, 0),
            ("independent", "This is an unrelated observation.", SECOND, 1),
        ]:
            fake.replies[:] = [text(answer)]
            started = (
                c.post(
                    "/runs",
                    headers={"Idempotency-Key": key},
                    json={
                        "mode": "agent",
                        "request": {"prompt": "report", "memory": {"project": "red"}},
                    },
                )
                .raise_for_status()
                .json()
            )
            assert worker.once()
            assert DOC in str(fake.requests[-1]) and "Reviewed observation" not in str(
                fake.requests[-1]
            )
            rid = started["id"]
            derived = ("/runs/" + rid + "/memory-changes", db.events(OWNER, rid)[-1]["id"])
            change = candidate(c, derived, "replace" if version else "create", path, version)
            assert review(c, actors, change).status_code == 204
        assert review(c, actors, candidate(c, src, "withdraw")).status_code == 204
        assert c.get(DOC).status_code == 404
        assert c.get(NEW).status_code == 404
        assert c.get(SECOND).json() == {
            "version": 2,
            "content": "This is an unrelated observation.",
        }
