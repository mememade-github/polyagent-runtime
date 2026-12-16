"""Real PostgreSQL and loopback HTTP, scripted model and A2A responses."""

import json
import secrets
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from fake_inference import text
from fastapi.testclient import TestClient
from test_authorization import OWNER, instance, rules, submit  # noqa: F401
from test_runtime import auth, person

from polyagent_runtime import a2a_client
from polyagent_runtime.api import create_app
from polyagent_runtime.authorization import Peer
from polyagent_runtime.storage import _digest


def card(endpoint):
    return {
        "name": "Measure",
        "version": "1",
        "description": "Text",
        "skills": [{"id": "sum"}],
        "supportedInterfaces": [
            {"protocolBinding": "HTTP+JSON", "protocolVersion": "1.0", "url": endpoint}
        ],
        "capabilities": {"streaming": True, "pushNotifications": True},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
    }


def task(state="WORKING", prefix="a"):
    return {
        "id": "r7",
        "contextId": "c1",
        "status": {"state": "TASK_STATE_" + state},
        "artifacts": [{"artifactId": "value", "parts": [{"text": prefix}]}],
    }


class PeerHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        s = self.server
        if self.headers.get("Authorization") != "Bearer " + s.key:
            self.send_error(401)
            return
        if self.path == "/.well-known/agent-card.json":
            value = s.card
        else:
            if self.command == "POST":
                s.posts.append(
                    (self.path, json.loads(self.rfile.read(int(self.headers["content-length"]))))
                )
            if not s.replies:
                self.close_connection = True
                return
            value = s.replies.pop(0)
        if self.path == "/message:send":
            s.context = s.posts[-1][1]["message"]["contextId"]
        # c1 denotes the context proposed by the client. Leave foreign IDs untouched.
        packet = json.dumps(value).replace('"c1"', json.dumps(getattr(s, "context", None))).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/a2a+json")
        self.send_header("Content-Length", str(len(packet)))
        self.end_headers()
        self.wfile.write(packet)

    do_POST = do_GET


@pytest.fixture
def link(instance, tmp_path, monkeypatch):  # noqa: F811
    store, model, worker = instance
    with ThreadingHTTPServer(("127.0.0.1", 0), PeerHandler) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}/"
        server.key = secrets.token_urlsafe(36)
        server.posts = []
        server.replies = []
        server.card = card(endpoint)
        t = Thread(target=server.serve_forever, daemon=True)
        t.start()
        sender = person(*OWNER, id="sender")
        reviewer = person(*OWNER, id="review", approve=True)
        notifier = person(*OWNER, id="signal").model_copy(update={"notice_only": True})
        policy = rules(model.url)
        policy.markers["add19"] = "internal"
        peer = Peer(
            tenant=OWNER[0],
            user=OWNER[1],
            actor="sender",
            notifier="signal",
            endpoint=endpoint,
            callback="https://runtime/",
            external=False,
            skill="sum",
            card=_digest(server.card),
            result="default",
        )
        policy.peers = {"math": peer}
        policy.classes["default"].peers = ["math"]
        path = tmp_path / "link.json"
        path.write_text(
            json.dumps(
                {"math": {"identity": _digest(["math", peer.model_dump()]), "token": server.key}}
            )
        )
        path.chmod(0o600)
        monkeypatch.setenv("RUNTIME_AGENT_CREDENTIALS", str(path))
        store.install_policy(policy, 0)
        model.replies[:] = [text("private local data", usage={"total_tokens": 18})]
        rid = submit(store)
        assert worker.once()
        app = create_app(
            store, [sender, reviewer, notifier], worker.gateway, mode="agent", embedded_worker=False
        )
        try:
            with TestClient(app, headers=auth(sender)) as client:

                def new(value):
                    return client.post(f"/runs/{rid}/remote", json={"peer": "math", "text": value})

                out = new("add")
                assert out.status_code == 201, out.json().get("detail")
                root = "/remote/" + out.json()["id"]
                assert new("add").json() == out.json()

                def read():
                    return client.get(root).raise_for_status().json()

                def act(action, digest=None, answer=None):
                    return client.post(
                        root + "/actions",
                        json={
                            "action": action,
                            "text": answer,
                            "digest": digest or read()["digest"],
                        },
                    )

                def approve(digest=None, grant=True):
                    return client.post(
                        root + "/review",
                        headers=auth(reviewer),
                        json={"approve": grant, "digest": digest or read()["digest"]},
                    )

                server.act, server.read, server.approve = act, read, approve
                server.rotate = lambda: store.install_policy(policy, 1)
                server.path = path
                server.new = new
                server.reviewer = auth(reviewer)
                server.report = rid
                server.actor = auth(sender)
                server.without_listener = lambda: create_app(
                    store, [sender, reviewer], worker.gateway, mode="agent", embedded_worker=False
                )
                server.c, server.root, server.notify = client, root, auth(notifier)
                yield server
                assert len(model.requests) == 1
                assert "private local data" not in str(server.posts)
        finally:
            server.shutdown()
            t.join(timeout=5)


@pytest.mark.parametrize(
    "mode",
    [
        "grant",
        "deny",
        "key",
        "pin",
        "permissions",
        "lost",
        "metadata",
        "rotation",
        "cancel",
        "wrong_task",
        "collision",
        "input",
    ],
)
def test_peer(link, mode):
    s = link
    first = s.read()["digest"]
    assert s.c.get(s.root, headers=s.notify).status_code == 403
    assert s.act("send").status_code == 403
    assert not s.posts
    if mode == "deny":
        assert s.approve(grant=False).is_success
        assert s.approve().status_code == 409
        assert s.act("send").status_code == 403 and not s.posts
        return
    assert s.approve().is_success
    if mode == "rotation":
        s.rotate()
        assert s.act("send", first).status_code == 409 and not s.posts
        return
    if mode in ("key", "pin", "permissions"):
        if mode == "key":
            s.key = secrets.token_urlsafe()
        if mode == "pin":
            s.card["version"] = "2"
        if mode == "permissions":
            s.path.chmod(0o644)
        assert s.act("send").status_code == 422 and not s.posts
        assert not s.read()["state"]["unknown"]
        return
    if mode == "metadata":
        s.replies = [{"task": {**task(), "metadata": {"tools": ["shell"]}}}]
    if mode in ("lost", "metadata"):
        assert s.act("send").status_code == 409
        assert s.read()["state"]["unknown"] == "send"
        assert s.act("send").status_code == 409 and len(s.posts) == 1
        return
    if mode == "input":
        value = task("INPUT_REQUIRED")
        value["status"]["message"] = {
            "messageId": "q",
            "taskId": "r7",
            "contextId": "c1",
            "role": "ROLE_AGENT",
            "parts": [{"text": "amount?"}],
        }
        s.replies = [{"task": value}, {"task": task("COMPLETED", "abc")}]
        assert s.act("send").is_success
        assert s.act("answer", answer="one").is_success
        assert s.act("send").status_code == 403 and s.approve(first).status_code == 409
        assert s.approve().is_success and s.act("send").is_success
        msg = s.posts[-1][1]["message"]
        assert (
            msg["contextId"] == _digest(["polyagent.remote.v1", s.root.split("/")[-1]])
            and msg["taskId"] == "r7"
            and msg["parts"] == [{"text": "one"}]
        )
        return
    s.replies = [{"task": task()}]
    if mode == "collision":
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: s.act("send", first).status_code, range(2)))
        assert sorted(outcomes) == [200, 409] and len(s.posts) == 1
        return
    assert s.act("send").is_success
    assert (
        s.posts[0][1]["configuration"]["taskPushNotificationConfig"]["url"]
        == "https://runtime" + s.root + "/notice"
    )
    notice = {"task": {**task("COMPLETED", "ab"), "contextId": s.context}}

    def post():
        return s.c.post(s.root + "/notice", headers=s.notify, json=notice)

    assert post().status_code == 204 and post().status_code == 204
    assert s.read()["notice"] and s.read()["state"]["observation"]["status"] == "WORKING"
    if mode == "cancel":
        s.replies = [task("CANCELED")]
        assert s.act("cancel").json()["status"] == "CANCELED"
        assert post().status_code == 409 and s.act("get").status_code == 409
    elif mode == "wrong_task":
        notice["task"]["id"] = "foreign"
        assert post().status_code == 422
        s.replies = [{**task(), "contextId": "foreign"}, task("COMPLETED", "b")]
        for _ in range(2):
            assert s.act("get").status_code == 422
        assert s.read()["state"]["observation"]["artifacts"] == {"value": "a"}
    else:
        s.replies = [task("COMPLETED", "ab")]
        assert s.act("get").is_success and s.read()["state"]["observation"]["artifacts"] == {
            "value": "ab"
        }
        assert not s.read()["notice"] and post().status_code == 409


@pytest.mark.parametrize("reason", ["duplicate", "unknown", "prior", "context"])
def test_artifact_boundaries(reason):
    old = a2a_client._snapshot(task(), None)
    chunk = {
        "taskId": "r7",
        "contextId": "c1",
        "artifact": {"artifactId": "value", "parts": [{"text": "b"}]},
        "append": True,
        "lastChunk": True,
    }
    initial = {"task": task()}
    data = [initial, {"artifactUpdate": chunk}]
    assert a2a_client._stream(data, old)["artifacts"] == {"value": "ab"}
    if reason == "duplicate":
        data.append(data[1])
    if reason == "unknown":
        chunk["artifact"]["artifactId"] = "else"
    if reason == "prior":
        initial["task"] = task(prefix="changed")
    if reason == "context":
        chunk["contextId"] = "elsewhere"
    with pytest.raises(a2a_client.Invalid):
        a2a_client.checked(lambda: a2a_client._stream(data, old))


def test_callback_scope_and_peer_reuse(link):
    s = link
    assert s.new("SENSITIVE").status_code == 403
    assert (
        s.c.post(
            "/runs/" + s.report + "/remote",
            json={"peer": "math", "text": "add", "callback": "http://localhost/"},
        ).status_code
        == 422
    )
    assert s.approve().is_success
    with TestClient(s.without_listener(), headers=s.actor) as c:
        assert (
            c.post(
                s.root + "/actions", json={"action": "send", "digest": s.read()["digest"]}
            ).status_code
            == 403
        )
        assert not s.posts
    s.replies = [{"task": task()}, {"task": task()}]
    assert s.act("send").is_success
    other = "/remote/" + s.new("second").json()["id"]
    digest = s.c.get(other).json()["digest"]
    assert s.c.post(
        other + "/review", headers=s.reviewer, json={"digest": digest, "approve": True}
    ).is_success
    assert (
        s.c.post(other + "/actions", json={"action": "send", "digest": digest}).status_code == 409
    )
    assert s.c.get(other).json()["state"]["unknown"] == "send"
    assert s.read()["state"]["observation"]["task"] == "r7"


def test_loss_after_followup_cannot_send_twice(link):
    s = link
    asked = task("INPUT_REQUIRED")
    asked["status"]["message"] = {
        "messageId": "q",
        "taskId": "r7",
        "contextId": "c1",
        "role": "ROLE_AGENT",
        "parts": [{"text": "amount?"}],
    }
    s.replies = [{"task": asked}]
    assert s.approve().is_success and s.act("send").is_success
    assert s.act("answer", answer="23").is_success
    assert s.approve().is_success
    assert s.act("send").status_code == 409
    assert len(s.posts) == 2 and s.read()["state"]["unknown"] == "send"
    assert s.act("send").status_code == 409
    s.replies = [asked, task("COMPLETED", "ab")]
    assert s.act("get").status_code == 409
    assert s.act("get").is_success
    assert len(s.posts) == 2 and len(s.read()["decisions"]) == 2


def test_revoke_during_discovery(link, monkeypatch):
    s = link
    assert s.approve().is_success
    verify = a2a_client.Client.verify

    def rotate(client):
        verify(client)
        s.rotate()

    monkeypatch.setattr(a2a_client.Client, "verify", rotate)
    assert s.act("send").status_code == 409
    assert not s.posts


@pytest.mark.parametrize("mode", ["context", "fragments"])
def test_remote_context(link, mode):
    s = link
    assert s.approve().is_success
    if mode == "context":
        s.replies = [{"task": {**task(), "contextId": "other"}}]
        assert s.act("send").status_code == 409
        assert s.read()["state"]["unknown"] == "send"
        return
    question = task("INPUT_REQUIRED")
    question["status"]["message"] = {
        "messageId": "q",
        "taskId": "r7",
        "contextId": "c1",
        "role": "ROLE_AGENT",
        "parts": [{"text": "amount?"}],
    }
    s.replies = [{"task": question}]
    assert s.act("send").is_success
    assert s.act("answer", answer="19").status_code == 403
    assert len(s.posts) == 1 and s.read()["state"]["pending"] is None
