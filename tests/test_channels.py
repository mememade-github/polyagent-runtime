"""Channel credentials, device signatures, session admission and durable result delivery."""

import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fake_inference import text, tool_call
from fastapi.testclient import TestClient
from test_authorization import OWNER, instance, rules  # noqa: F401
from test_workspace import IMAGE

from polyagent_runtime.api import Principal, create_app
from polyagent_runtime.channels import Message, Query, Receipt, signing_bytes
from polyagent_runtime.executor import Executor
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import Store


class Device:
    def __init__(self, name, room):
        self.key = Ed25519PrivateKey.generate()
        self.caller = Principal(
            tenant=OWNER[0],
            user=OWNER[1],
            id=name,
            token=token_urlsafe(40),
            channel={
                "provider": "local",
                "account": "sam",
                "room": room,
                "device": name,
                "public_key": self.key.public_key().public_bytes_raw().hex(),
            },
        )

    def signed(self, body):
        content = signing_bytes(OWNER, self.caller.id, self.caller.channel, body)
        return {"signature": self.key.sign(content).hex(), "body": body.model_dump()}

    def send(self, client, body):
        return client.post("/channel", json=self.signed(body), headers=auth(self.caller))


def auth(caller):
    return {"Authorization": "Bearer " + caller.token.get_secret_value()}


@pytest.fixture
def system(instance):  # noqa: F811
    old, fake, worker = instance
    store = Store(old.dsn, workspace_image=IMAGE)
    policy = rules(fake.url)
    first = Device("sender", "alpha")
    other = Device("other", "beta")
    reviewer = Principal(
        tenant=OWNER[0], user=OWNER[1], id="review", token=token_urlsafe(40), approve=True
    )
    policy.subjects[0].channel = first.caller.channel
    policy.subjects.append(
        policy.subjects[0].model_copy(update={"channel": other.caller.channel, "id": "other"})
    )
    for item in policy.classes.values():
        item.targets = ["local"]
        item.tools = ["workspace_read", "ask_user", "read_document"]
        item.delivery = ["channel"]
    policy.results["workspace_read"] = "internal"
    principals = [first.caller, other.caller, reviewer]

    def start():
        return create_app(store, principals, worker.gateway, mode="agent", embedded_worker=False)

    executor = Executor(IMAGE, 1)
    return (
        start,
        policy,
        first,
        other,
        reviewer,
        store,
        fake,
        Worker(store, worker.gateway, "agent", executor=executor),
    )


def message(name="event1", content="215"):
    return Message(kind="direct", message=name, prompt="read note.txt", files={"note.txt": content})


def test_reconnect_and_receive_once(system):
    start, policy, first, other, reviewer, store, fake, worker = system
    query = Query(message="event1")
    with TestClient(start()) as client:
        assert first.send(client, message()).status_code == 403
        store.install_policy(policy, 0)
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda _: first.send(client, message()), range(2)))
        assert [r.status_code for r in replies] == [200, 200], [r.text for r in replies]
        assert replies[0].json() == replies[1].json()
        data = replies[0].json()
        rid = data["id"]
        assert data["attachments"] == {"note.txt": sha256(b"215").hexdigest()}
        assert first.send(client, message(content="changed")).status_code == 409
        assert first.send(client, query).json()["status"] == "queued"
        assert other.send(client, query).status_code == 404
        assert client.get(f"/runs/{rid}", headers=auth(first.caller)).status_code == 403
        assert (
            client.post("/channel", json=first.signed(query), headers=auth(reviewer)).status_code
            == 403
        )
    fake.replies[:] = [
        tool_call(json.dumps({"path": "note.txt", "offset": 0}), name="workspace_read"),
        text("received 215"),
    ]
    assert worker.once()
    pending = store.get_run(OWNER, rid)
    approval = pending["approval"]
    assert approval, pending
    with TestClient(start()) as client:
        url = f"/approvals/{approval['id']}/decision"
        body = {"approve": True, "digest": approval["digest"]}
        assert client.post(url, json=body, headers=auth(first.caller)).status_code == 403
        client.post(url, json=body, headers=auth(reviewer)).raise_for_status()
    assert worker.once()
    assert not worker.once()
    assert len(fake.requests) == 2
    assert json.loads(fake.requests[1]["messages"][-1]["content"])["text"] == "215"
    assert store.workspace(OWNER, pending["session_id"])["version"] == 1
    with TestClient(start()) as client:
        assert first.send(client, message()).json() == data
        assert other.send(client, query).status_code == 404
        policy.classes["internal"].delivery = []
        store.install_policy(policy, 1)
        assert first.send(client, query).status_code == 403
        policy.classes["internal"].delivery = ["channel"]
        store.install_policy(policy, 2)
        outcome = first.send(client, query).json()
        assert outcome["result"] == "received 215", outcome
        assert outcome["result_origin"] == "model"
        assert first.send(client, query).json() == outcome
        ack = Receipt(message=query.message, event_id=outcome["event_id"])
        assert other.send(client, ack).status_code == 404
        assert (
            first.send(client, Receipt(message=query.message, event_id=str(uuid4()))).status_code
            == 409
        )
        policy.subjects.pop(0)
        store.install_policy(policy, 3)
        assert first.send(client, query).status_code == 403
        assert first.send(client, ack).status_code == 403
        assert first.send(client, message()).status_code == 403
        policy.subjects.insert(
            0,
            policy.subjects[-1].model_copy(
                update={"id": "sender", "channel": first.caller.channel}
            ),
        )
        store.install_policy(policy, 4)
        for request in (ack, ack, query):
            response = first.send(client, request).json()
            assert response["acknowledged"] and "result" not in response
    with store._transaction("api", OWNER) as db:
        for table in ("sessions", "runs", "delivery_receipts", "workspace_revisions"):
            assert db.execute("SELECT count(*) FROM " + table).fetchone()["count"] == 1
    assert not worker.once()


def test_forwarded_or_altered_data_and_rotation(system):
    start, policy, first, other, _reviewer, store, fake, worker = system
    store.install_policy(policy, 0)
    with TestClient(start()) as client:

        def submit(envelope):
            return client.post("/channel", json=envelope, headers=auth(first.caller))

        bad = first.signed(message())
        bad["body"]["kind"] = "forwarded"
        assert submit(bad).status_code == 422
        assert submit(other.signed(message())).status_code == 403
        bad = first.signed(message())
        bad["body"]["files"]["note.txt"] = "replacement"
        assert submit(bad).status_code == 403
        bad = first.signed(message())
        bad["body"]["approve"] = True
        assert submit(bad).status_code == 422
        for path in ("../file", "https://other/notes", "/private"):
            assert (
                first.send(
                    client, Message(kind="direct", message="bad", prompt="read", files={path: "x"})
                ).status_code
                == 422
            )
        assert not worker.once()
        accepted = first.send(client, message())
        assert accepted.status_code == 200
        policy.subjects[0].channel = Device("sender", "elsewhere").caller.channel
        store.install_policy(policy, 1)
        assert first.send(client, Query(message="event1")).status_code == 403
    assert worker.once()
    assert not fake.requests
    assert store.get_run(OWNER, accepted.json()["id"])["error"] == "policy_access"
