"""Use a disposable, otherwise idle PostgreSQL database for these tests."""

import json
import os
import subprocess
import sys
from secrets import token_urlsafe
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from polyagent_runtime.api import Principal, create_app
from polyagent_runtime.gateway import Gateway
from polyagent_runtime.harness import invoke
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import Store


def person(tenant, user="alex", *, approve=False, id=None):
    return Principal(
        tenant=tenant,
        user=user,
        token=token_urlsafe(),
        approve=approve,
        id=id if id is not None else uuid4().hex,
    )


def auth(p):
    return {"Authorization": "Bearer " + p.token.get_secret_value()}


@pytest.fixture
def store():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to an isolated PostgreSQL database")
    db = Store(url)
    db.migrate()
    return db


def test_credentials():
    p = person("one")
    with pytest.raises(ValueError):
        create_app(None, [p, p])
    with pytest.raises(ValueError):
        create_app(None, [])
    with pytest.raises(ValueError):
        create_app(None, [p, person("one", id=p.id)])
    with pytest.raises(ValueError):
        Principal(tenant="one", user="alex", token=token_urlsafe())
    with pytest.raises(ValueError):
        create_app(None, [p, person("one", id=p.token.get_secret_value())])
    create_app(None, [p, person("another", id=p.id)])


def test_disabled_tools():
    class Text:
        def complete(self, messages, *, max_tokens):
            assert messages[-1]["role"] == "user"
            return '{"name":"execute","arguments":{"cmd":"unused"}}', None

    job = {"mode": "local", "prompt": "read /memories/report.txt@1", "approved": None}
    reply, usage = invoke(job, [], Text(), lambda _: pytest.fail("read a document"))
    assert reply.startswith('{"name":"execute"')
    assert usage is None


def test_restart(store):
    tenant = uuid4().hex
    owner, approver = person(tenant), person(tenant, approve=True)
    stranger = person("other", approve=True)
    app = create_app(store, [owner, approver, stranger], embedded_worker=False)
    client = TestClient(app)
    with client as c:
        assert c.get("/health/ready").json()["mode"] == "demo"
        assert c.post("/sessions").status_code == 401
        c.headers.update(auth(owner))
        sid = c.post("/sessions").json()["id"]
        path = "/memories/report.txt"
        doc = {"if_version": 0, "content": "fixture " + uuid4().hex}
        assert c.put(path, json=doc).json() == {"version": 1}
        assert c.get(path, headers=auth(stranger)).status_code == 404
        assert c.put(path, json=doc).status_code == 409
        route = f"/sessions/{sid}/runs"
        key = {"Idempotency-Key": "one"}
        body = {"prompt": f"read {path}@1"}
        bad = c.post(route, headers=key, json={**body, "tenant": "other", "model": "public"})
        assert bad.status_code == 422 and "other" not in bad.text
        keys = [("Idempotency-Key", "x"), ("Idempotency-Key", "y")]
        assert c.post(route, headers=keys, json=body).status_code == 422
        rid = c.post(route, headers=key, json=body).json()["id"]
        assert c.post(route, headers=key, json=body).json()["id"] == rid
        assert c.post(route, headers=key, json={"prompt": "two"}).status_code == 409
        url = f"/runs/{rid}"
        assert c.get(url, headers=auth(stranger)).status_code == 404
        assert c.get(url + "/events", headers=auth(stranger)).status_code == 404

        def process():
            subprocess.run(
                [sys.executable, "-c", "from polyagent_runtime.cli import main; main()", "once"],
                env={
                    **os.environ,
                    "DATABASE_URL": store.dsn,
                    "RUNTIME_MODE": "demo",
                    "RUNTIME_TRACE": "off",
                },
                timeout=45,
                check=True,
            )

        process()
        waiting = c.get(url).json()
        assert waiting["status"] == "awaiting_approval"
        approval = waiting["approval"]
        assert approval["call"]["path"] == path
        assert doc["content"] not in c.get(url + "/events").text
        decision = f"/approvals/{approval['id']}/decision"
        permit = {"digest": approval["digest"], "approve": True}
        assert c.post(decision, json=permit).status_code == 403
        assert c.post(decision, json=permit, headers=auth(stranger)).status_code == 404
        c.headers.update(auth(approver))
        duplicate = json.dumps(permit).replace(
            '"approve": true', '"approve": false, "approve": true'
        )
        assert (
            c.post(
                decision, headers={"Content-Type": "application/json"}, content=duplicate
            ).status_code
            == 422
        )
        forged = {**permit, "digest": "0" * 64}
        assert c.post(decision, json=forged).status_code == 409
        assert c.post(decision, json=permit).status_code == 204
        assert c.post(decision, json=permit).status_code == 409
        process()
        final = c.get(url).json()
        assert final["status"] == "succeeded"
        assert final["result"] == doc["content"]
        stream = c.get(url + "/events")
        assert stream.headers["content-type"].startswith("text/event-stream")
        assert stream.text.count("event: tool.completed") == 1
        last = stream.text.split("id: ")[-1].splitlines()[0]
        assert not c.get(url + "/events", headers={"Last-Event-ID": last}).text
        assert store.history(owner.owner, sid, "local") == []


def test_cancel(store):
    owner = person(uuid4().hex)
    with TestClient(create_app(store, [owner], embedded_worker=False), headers=auth(owner)) as c:
        sid = c.post("/sessions").json()["id"]
        rid = c.post(
            f"/sessions/{sid}/runs", headers={"Idempotency-Key": "demo"}, json={"prompt": "hello"}
        ).json()["id"]
        assert c.post(f"/runs/{rid}/cancel").status_code == 204
        assert c.get(f"/runs/{rid}").json()["status"] == "cancelled"


@pytest.mark.parametrize("finish", ["stop", "length"])
def test_local_completion(store, finish):
    def respond(req):
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "chat"}]})
        payload = json.loads(req.content)
        assert payload["model"] == "chat" and "tools" not in payload
        chunk = {"choices": [{"index": 0, "delta": {"content": "answer"}, "finish_reason": finish}]}
        return httpx.Response(
            200,
            text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
            headers={"Content-Type": "text/event-stream"},
        )

    gateway = Gateway("http://127.0.0.1/v1", "chat", None, transport=httpx.MockTransport(respond))
    owner = person(uuid4().hex)
    app = create_app(store, [owner], gateway, embedded_worker=False)
    with TestClient(app, headers=auth(owner)) as c:
        assert c.get("/health/ready").json()["mode"] == "local"
        sid = c.post("/sessions").json()["id"]
        rid = c.post(
            f"/sessions/{sid}/runs", headers={"Idempotency-Key": "local"}, json={"prompt": "hello"}
        ).json()["id"]
        assert Worker(store, gateway).once()
        final = c.get(f"/runs/{rid}").json()
        if finish == "stop":
            assert final["result"] == "answer"
        else:
            assert final["status"] == "failed" and final["result"] is None


def test_cancel_while_loading_history(store, monkeypatch):
    owner = (uuid4().hex, "sam")
    sid = store.create_session(owner)
    rid = store.enqueue(owner, sid, "cancel", "hello", "local")
    calls = []

    def cancel(*args):
        store.cancel(owner, rid)
        return []

    monkeypatch.setattr(store, "history", cancel)
    gateway = Gateway(
        "http://127.0.0.1/v1", "chat", None, transport=httpx.MockTransport(calls.append)
    )
    assert Worker(store, gateway).once()
    assert not calls
    assert store.get_run(owner, rid)["status"] == "cancelled"


def test_trace_contains_references_without_document_content(store, monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from polyagent_runtime import telemetry

    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry, "_tracer", provider.get_tracer("test"))
    p = person(uuid4().hex, approve=True)
    path = f"/memories/{uuid4().hex}.txt"
    text = uuid4().hex
    with TestClient(
        create_app(store, [p], embedded_worker=False, tracing=provider), headers=auth(p)
    ) as c:
        sid = c.post("/sessions").json()["id"]
        c.put(path, json={"content": text, "if_version": 0}).raise_for_status()
        rid = c.post(
            f"/sessions/{sid}/runs",
            json={"prompt": f"read {path}@1"},
            headers={"Idempotency-Key": "sample"},
        ).json()["id"]
        worker = Worker(store, None)
        worker.once()
        req = c.get(f"/runs/{rid}").json()["approval"]
        c.post(
            f"/approvals/{req['id']}/decision", json={"digest": req["digest"], "approve": True}
        ).raise_for_status()
        worker.once()
        assert c.get(f"/runs/{rid}").json()["result"] == text
    spans = exporter.get_finished_spans()
    tool = next(s for s in spans if s.name == "execute_tool")
    assert {s.name for s in spans if s.context.trace_id == tool.context.trace_id} == {
        "chat",
        "execute_tool",
        "invoke_agent",
    }
    encoded = "".join(s.to_json() for s in spans)
    assert sid in encoded and rid in encoded
    for secret in (text, path, p.token.get_secret_value()):
        assert secret not in encoded
    provider.shutdown()
