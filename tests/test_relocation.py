"""Transfers preserve one immutable selection and fence the old session."""

import os
from concurrent.futures import ThreadPoolExecutor
from secrets import token_urlsafe
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_runtime import auth, person
from test_workspace import change, grant
from test_workspace import proposal as tool

from polyagent_runtime.api import create_app
from polyagent_runtime.executor import Executor
from polyagent_runtime.gateway import Gateway
from polyagent_runtime.relocation import Pair
from polyagent_runtime.storage import StorageError, Store, _digest
from polyagent_runtime.workstation import Selection


@pytest.fixture
def database():
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Needs isolated PostgreSQL")
    store = Store(dsn, workspace_image="sha256:" + "b" * 64)
    store.migrate()
    return store


def test_transfer_and_fence(database):
    tenant = uuid4().hex
    sender = person(tenant)
    reviewer = person(tenant, approve=True)
    receiver = person(tenant)
    wrong = person(tenant, approve=True)
    outsider = person("different")
    pair = Pair(
        source="pc",
        server="east",
        tenant=tenant,
        user=sender.user,
        approver=reviewer.id,
        receiver=receiver.id,
        secret=token_urlsafe(),
    )
    gateway = Gateway("http://127.0.0.1:1/v1", "selected", "trial")

    def app(station=None, credentials=pair, route=gateway):
        return create_app(
            database,
            [sender, reviewer, wrong] if station else [receiver, outsider],
            route,
            mode="agent",
            embedded_worker=False,
            workstation=station,
            pair=credentials,
        )

    with (
        TestClient(app("pc"), headers=auth(reviewer)) as pc,
        TestClient(app(), headers=auth(receiver)) as remote,
    ):
        target = remote.get("/arrival").json()
        assert remote.get("/arrival", headers=auth(outsider)).status_code == 403
        proposal = {
            "target": target,
            "files": ["visible"],
            "history": [1, 3],
            "prompt": "another step",
            "max_tool_calls": 1,
        }
        profile = pc.get("/workstation", headers=auth(sender)).json()

        def submit(action=None):
            request = Selection(
                target=_digest(profile),
                binding="1" * 64,
                labels={"visible": "synthetic", "internal": "station"},
                files={"visible": "one", "internal": "confidential"},
                prompt="private prompt",
                classification="station",
                max_tool_calls=1,
            )
            result = pc.post(
                "/workstation/runs",
                headers={**auth(sender), "Idempotency-Key": uuid4().hex},
                json=request.model_dump(),
            )
            assert result.status_code == 202, result.text
            run = result.json()["id"]
            path = "/runs/" + run + "/transfer"
            assert pc.post(path, json=proposal).status_code == 409
            job = database.claim("worker", 30, "agent")
            assert job["id"] == run
            if action == "failed":
                database.fail(run, job["generation"], "test_failure")
            else:
                if action == "edit":
                    patch = tool(
                        "workspace_patch",
                        {"changes": [change("replace", "visible", "one", "altered")]},
                    )
                    job = grant(
                        (database, sender.owner, result.json()["session_id"]),
                        run,
                        job["generation"],
                        patch,
                    )
                    database.execute_workspace(
                        run,
                        job["generation"],
                        job["approved"],
                        Executor(database.workspace_image, 991),
                    )
                database.finish(run, job["generation"], "original answer", 1)
            return result.json()["session_id"], path

        _, failed = submit("failed")
        assert pc.post(failed, json=proposal).status_code == 409
        mixed, edited = submit("edit")
        assert database.workspace(sender.owner, mixed)["files"]["visible"] == "altered"
        assert pc.post(edited, json={**proposal, "history": []}).status_code == 403
        assert pc.get(edited).json()["cursor"] is None
        session, path = submit()
        draft = pc.post(path, json=proposal)
        assert draft.status_code == 200, draft.text
        assert pc.post(path, headers=auth(wrong), json=proposal).status_code == 403
        assert pc.post(path, json={**proposal, "history": [2]}).status_code == 422
        for name in ("internal", "missing"):
            assert pc.post(path, json={**proposal, "files": ["visible", name]}).status_code == 403
        allow = {**proposal, "approve": draft.json()["operation"]}
        database.put_workspace(sender.owner, session, {"visible": "changed"}, 1)
        assert pc.post(path, json=allow).status_code == 409
        assert pc.get(path).json()["cursor"] is None
        session, path = submit()
        assert pc.get(path + "/inquiry").status_code == 404
        options = [proposal, {**proposal, "history": []}]

        def review(body):
            return {**body, "approve": pc.post(path, json=body).json()["operation"]}

        offers = list(map(review, options))
        barrier = Barrier(2)

        def seal(body):
            barrier.wait(10)
            return pc.post(path, json=body)

        with ThreadPoolExecutor(2) as pool:
            attempts = list(pool.map(seal, offers))
        assert sorted(a.status_code for a in attempts) == [200, 409]
        packet = next(a.json() for a in attempts if a.status_code == 200)
        assert packet["body"]["files"] == {"visible": "one"}
        assert all(
            k not in str(packet)
            for k in ["private prompt", "original answer", "internal", "confidential"]
        )
        with pytest.raises(StorageError, match="conflict"):
            database.enqueue(sender.owner, session, "again", "again", "agent", workspace=True)
        with pytest.raises(StorageError, match="conflict"):
            database.put_workspace(sender.owner, session, {}, 1)
        assert remote.post("/arrival", json={**packet, "body": {}}).status_code == 403
        assert pc.get(path + "/inquiry", headers=auth(wrong)).status_code == 403
        inquiry = pc.get(path + "/inquiry").json()
        assert set(inquiry["body"]) == {"run", "session", "operation", "through", "until"}
        assert remote.post("/arrival/receipt", json=inquiry).status_code == 404
        assert remote.post("/arrival", json=inquiry).status_code == 403
        assert remote.post("/arrival/receipt", json=packet).status_code == 403
        other = Gateway("http://127.0.0.1:1/v1", "changed", "trial")
        with TestClient(app(route=other), headers=auth(receiver)) as changed:
            assert changed.post("/arrival", json=packet).status_code == 409
        revoked = Pair.model_validate({**pair.model_dump(), "secret": token_urlsafe()})
        with TestClient(app(credentials=revoked), headers=auth(receiver)) as changed:
            assert changed.post("/arrival", json=packet).status_code == 403
        expired = pair.sign("export", {**packet["body"], "until": 0})
        assert remote.post("/arrival", json=expired.model_dump()).status_code == 410
        with ThreadPoolExecutor(4) as pool:
            tickets = list(pool.map(lambda _: remote.post("/arrival", json=packet), range(4)))
        assert all(r.status_code == 202 and r.json() == tickets[0].json() for r in tickets)
        receipt = tickets[0].json()
        summary = receipt["body"]
        assert summary["session_id"] != session
        assert database.workspace(receiver.owner, summary["session_id"])["files"] == {
            "visible": "one"
        }
        assert pc.get(path).json()["confirmed_through"] is None
        assert pc.post(path + "/receipt", json=target).status_code == 403
        assert (
            remote.post("/arrival/receipt", json=inquiry, headers=auth(outsider)).status_code == 403
        )
        with TestClient(app(credentials=revoked), headers=auth(receiver)) as changed:
            assert changed.post("/arrival/receipt", json=inquiry).status_code == 403
        for fields, status in [
            ({"until": 0}, 410),
            ({"operation": "0" * 64}, 404),
            ({"through": 0}, 404),
        ]:
            invalid = pair.sign("inquiry", {**inquiry["body"], **fields})
            assert remote.post("/arrival/receipt", json=invalid.model_dump()).status_code == status
        with TestClient(app(route=other), headers=auth(receiver)) as changed:
            assert changed.post("/arrival", json=packet).status_code == 409
            assert changed.post("/arrival/receipt", json=inquiry).json() == receipt
        for _ in range(2):
            assert pc.post(path + "/receipt", json=receipt).json() == summary
        assert pc.get(path).json()["confirmed_through"] == 3
        database.cancel(receiver.owner, summary["id"])
        _, other_path = submit()
        other_draft = pc.post(other_path, json=proposal).json()
        second = pc.post(other_path, json={**proposal, "approve": other_draft["operation"]}).json()
        fresh = remote.post("/arrival", json=second).json()
        assert pc.post(other_path + "/receipt", json=receipt).status_code == 409
        assert pc.get(other_path).json()["confirmed_through"] is None
        assert pc.post(other_path + "/receipt", json=fresh).json() == fresh["body"]
        database.cancel(receiver.owner, fresh["body"]["id"])
