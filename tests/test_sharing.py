"""Share only the approved projection. Evaluate membership and grants on every read."""

import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_runtime import auth, person

from polyagent_runtime import sharing
from polyagent_runtime.api import create_app
from polyagent_runtime.gateway import Gateway
from polyagent_runtime.storage import Store


def test_separate_immutable_views(monkeypatch):
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Needs isolated PostgreSQL")
    store = Store(dsn, workspace_image="sha256:" + "b" * 64)
    store.migrate()
    tenant = uuid4().hex
    owner = person(tenant, approve=True)
    sender = person(tenant)
    member = person(tenant, user="alice").model_copy(update={"review_owner": owner.user})
    other = person(tenant, user="bob", id=member.id).model_copy(update={"review_owner": owner.user})
    outside = person("outside", user=member.user, id=member.id).model_copy(
        update={"review_owner": owner.user}
    )
    gateway = Gateway("http://127.0.0.1:1/v1", "test", "trial")

    def build(*team):
        return create_app(
            store, [owner, sender, *team], gateway, mode="agent", embedded_worker=False
        )

    for alias in ("artifact_only", "preview_only", "approve", "revise"):
        with pytest.raises(ValueError):
            build(member.model_copy(update={alias: True}))
    run = store.enqueue(
        owner.owner,
        None,
        "ready",
        "next",
        "agent",
        recipient=sender.id,
        workspace=True,
        initial_files={"visible": "snapshot", "ignored": "not shared"},
        arrival={
            "classification": "synthetic",
            "history": [{"seq": 1, "kind": "run.queued"}],
            "through": 5,
        },
    )
    path = "/runs/" + run
    request = {
        "id": uuid4().hex,
        "classification": "synthetic",
        "result": True,
        "history": False,
        "files": [],
        "viewer": member.id,
        "viewer_user": member.user,
        "seconds": 60,
    }
    with TestClient(build(member, other, outside), headers=auth(owner)) as c:

        def offer(**kw):
            return c.post(path + "/shares", json={**request, **kw})

        assert offer().status_code == 409
        job = store.claim("worker", 60, "agent")
        assert job["id"] == run
        store.finish(run, job["generation"], "answer", 1)
        assert offer(viewer="unknown").status_code == 422
        assert offer(result=False).status_code == 422
        assert c.post(path + "/shares", headers=auth(sender), json=request).status_code == 403
        summary = c.get(path + "/summary").json()
        assert summary["status"] == "succeeded" and "answer" not in str(summary)
        view = offer().json()
        assert offer(approve=view["digest"], history=True).status_code == 409
        grant = offer(approve=view["digest"]).json()
        assert grant == offer(approve=view["digest"]).json()
        link = grant["path"]

        def get(actor=member, route=link):
            return c.get(route, headers=auth(actor))

        assert (
            get().json()
            == view["view"]
            == {"result": "answer", "id": run, "session_id": job["session_id"]}
        )
        assert get(other).status_code == get(outside).status_code == 404
        assert get(sender).status_code == 403
        assert get(route=path + "/summary").status_code == 403
        assert get(route=link + "?files=all").status_code == 400
        assert get(route=path).status_code == 403
        assert c.delete(link, headers=auth(member)).status_code == 403
        assert c.post("/sessions", headers=auth(member)).status_code == 403
        with TestClient(build(other, outside), headers=auth(member)) as removed:
            assert removed.get(link).status_code == 401
        extra = {"id": uuid4().hex, "result": False, "files": ["visible"], "history": True}
        review = offer(**extra).json()
        second = offer(**extra, approve=review["digest"]).json()["path"]
        store.put_workspace(owner.owner, job["session_id"], {"visible": "later revision"}, 1)
        content = get(route=second).json()
        assert content["files"] == {"visible": "snapshot"}
        assert "result" not in content and "ignored" not in str(content)
        assert content["history"]["prompt"] == "next"
        assert [e["kind"] for e in content["history"]["server"]] == ["run.queued", "run.succeeded"]
        materialize = sharing._materialize

        def revoke_during_read(*args):
            body = materialize(*args)
            assert c.delete(link).status_code == 204
            return body

        with monkeypatch.context() as patch:
            patch.setattr(sharing, "_materialize", revoke_during_read)
            assert get().status_code == 404
        assert offer(approve=view["digest"]).json()["revoked_at"]
        assert get().status_code == 404 and get(route=second).json() == content
        assert c.delete(second).status_code == 204
        assert get(route=second).status_code == 404
