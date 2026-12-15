"""Exercise decisions against real PostgreSQL roles and an offline browser.

Only the broker transport and model replies in this file are scripted.
"""

import os
from hashlib import sha256
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from fake_inference import FakeInference, text
from fastapi.testclient import TestClient
from test_workspace import KEY, scripted

from polyagent_runtime import submissions
from polyagent_runtime.api import Principal, create_app
from polyagent_runtime.executor import Executor
from polyagent_runtime.gateway import Gateway
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import Store


@pytest.fixture
def receiver():
    return submissions.Receiver(
        tenant=uuid4().hex,
        user="author",
        approver="sender",
        recipient="orders",
        operation="save",
        compensate="undo",
        fields=["item"],
        revision="first",
        socket="/run/example.sock",
        contract="atomic-receipt-v1",
    )


@pytest.mark.parametrize(
    "fault",
    [
        "recipient",
        "digest",
        "id",
        "operation",
        "original",
        "receipt",
        "status",
        "body_sha256",
        "extra",
    ],
)
def test_lookup_never_reposts_or_accepts_unbound_receipts(receiver, fault, monkeypatch):
    intent = {
        "id": str(uuid4()),
        "recipient": "orders",
        "operation": "save",
        "original": None,
        "body_sha256": sha256(b"item=paper").hexdigest(),
    }
    row = {"digest": "a" * 64, "intent": intent}
    expected = {**intent, "digest": row["digest"], "status": "applied", "receipt": "r-1"}

    def lookup(route, method, path, **kwargs):
        assert method == "GET" and path == "/operations/" + intent["id"] and "content" not in kwargs
        return {**expected, fault: "" if fault == "receipt" else "unbound"}

    monkeypatch.setattr(submissions, "_request", lookup)
    assert submissions._exchange(receiver, row, send=False) is None


def test_broker_contract_required_before_post(receiver, monkeypatch):
    def other(route, method, path, **kwargs):
        assert method == "GET" and path == "/capabilities"
        return {**route.capability(), "revision": "other"}

    monkeypatch.setattr(submissions, "_request", other)
    row = {
        "intent": {
            "id": str(uuid4()),
            "recipient": "orders",
            "operation": "save",
            "original": None,
        },
        "digest": "a" * 64,
    }
    assert submissions._exchange(receiver, row, send=True) is False


def test_reviewed_submission_and_compensation(receiver, monkeypatch):
    image = os.getenv("RUNTIME_TEST_CONTROL_IMAGE")
    dsn = os.getenv("TEST_DATABASE_URL")
    if not image or not dsn:
        pytest.skip("Requires the current browser image and an isolated database")
    executor = Executor(image, int(os.environ["RUNTIME_TEST_KVM_GID"]))
    store = Store(dsn, workspace_image=image, browser=True)
    store.migrate()
    store.check(worker=True)

    def principal(name, tenant):
        return Principal(
            token=token_urlsafe(), tenant=tenant, user=receiver.user, approve=True, id=name
        )

    sender = principal(receiver.approver, receiver.tenant)
    other = principal("second", receiver.tenant)
    outsider = principal("outsider", uuid4().hex)

    def headers(p):
        return {"Authorization": "Bearer " + p.token.get_secret_value()}

    sid = store.create_session(sender.owner)
    files = {
        "paper.html": '<form method="post" action="/submit"><input name="item" value="paper"><button id="send">Save</button></form>'
    }
    store.put_workspace(sender.owner, sid, files, 0)
    run = store.enqueue(
        sender.owner,
        sid,
        "id",
        "prepare",
        "agent",
        workspace=True,
        browser=True,
        browser_interactions=True,
        max_tool_calls=2,
    )
    path = "/runs/" + run + "/submissions"
    calls = []

    def request(route, method, url, **kw):
        if url == "/capabilities":
            return receiver.capability()
        calls.append((method, url, kw.get("content")))
        h = kw["headers"]
        if method == "POST" and h["X-Operation"] == "save":
            raise OSError()
        return {
            "id": url.split("/")[-1],
            "digest": h["X-Intent"],
            "recipient": "orders",
            "operation": h["X-Operation"],
            "original": h.get("X-Original"),
            "body_sha256": sha256(b"item=paper" if method == "GET" else b"").hexdigest(),
            "receipt": "stored-" + h["X-Operation"],
            "status": "applied",
        }

    monkeypatch.setattr(submissions, "_request", request)
    nav = {
        "files": list(files),
        "tabs": list(files),
        "tab": 0,
        "visit": "",
        "back": False,
        "frame": "",
    }
    with FakeInference(KEY, replies=[scripted("workspace_browser", nav)]) as fake:
        gateway = Gateway(fake.url, "local-agent", KEY)
        worker = Worker(store, gateway, "agent", executor=executor)
        assert worker.once()

        def authorize():
            grant = store.get_run(sender.owner, run)["approval"]
            store.decide(sender.owner, grant["id"], grant["digest"], True, sender.id)
            return grant["call"]["id"]

        args = {
            "verb": "prepare",
            "target": "send",
            "reference": authorize(),
            "value": "orders",
            "expected": "save",
            "confirm": "",
        }
        fake.replies.extend([scripted("workspace_interact", args), text("draft")])
        assert worker.once()
        authorize()
        assert worker.once()
        assert not calls
        app = create_app(
            store,
            [sender, other, outsider],
            gateway,
            mode="agent",
            embedded_worker=False,
            receivers=(receiver,),
        )
        with TestClient(app, headers=headers(sender)) as client:
            assert client.post(path, headers=headers(other)).status_code == 403
            offer = client.post(path).raise_for_status().json()
            assert not calls and client.get(path, headers=headers(outsider)).json() == []
            assert client.post(path).status_code == 409
            identifier = offer["id"]
            decision = "/submissions/" + identifier + "/decision"
            data = {"digest": offer["digest"], "approve": True}
            assert client.post(decision, json={**data, "digest": "0" * 64}).status_code == 409
            assert client.post(decision, json=data, headers=headers(other)).status_code == 403
            assert client.post(decision, json=data).json()["status"] == "unknown"
            assert client.post(decision, json=data).status_code == 409
            compensate = path + "/" + identifier + "/compensation"
            assert client.post(compensate).status_code == 409
            for _ in range(2):
                result = client.post("/submissions/" + identifier + "/reconcile").json()
                assert (
                    result["status"] == "applied" and result["receipt"]["receipt"] == "stored-save"
                )
            cancelled = client.post(compensate).raise_for_status().json()
            rejected = client.post(
                "/submissions/" + cancelled["id"] + "/decision",
                json={"approve": False, "digest": cancelled["digest"]},
            )
            assert rejected.raise_for_status().json()["status"] == "cancelled"
            undo = client.post(compensate).raise_for_status().json()
            assert cancelled["id"] != undo["id"]
            assert undo["original"] == identifier and undo["id"] != identifier
            assert len(calls) == 2
            post = client.post(
                "/submissions/" + undo["id"] + "/decision",
                json={"approve": True, "digest": undo["digest"]},
            )
            assert post.raise_for_status().json()["receipt"]["receipt"] == "stored-undo"
            assert client.post(compensate).status_code == 409
    assert calls == [
        ("POST", "/operations/" + identifier, b"item=paper"),
        ("GET", "/operations/" + identifier, None),
        ("POST", "/operations/" + undo["id"], b""),
    ]
