"""Use a disposable, otherwise idle PostgreSQL database for these tests."""

import json
import os
import subprocess
import sys
import time
from secrets import token_urlsafe
from uuid import UUID, uuid4

import httpx
import pytest
from fake_inference import STRICT_REJECTED, FakeInference, text, tool_call
from fastapi.testclient import TestClient

from polyagent_runtime.api import Principal, create_app
from polyagent_runtime.gateway import Completion, Gateway, GatewayError
from polyagent_runtime.harness import TOOL, invoke
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import Limits, Store

KEY = "synthetic-gateway-key"
MODEL = "local-agent"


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
    with pytest.raises(ValueError):
        create_app(None, [p.model_copy(update={"approve": True, "preview_only": True})])
    create_app(None, [p, person("another", id=p.id)])


def test_readiness_never_discloses_the_key_to_direct_inference(store):
    with FakeInference(None, MODEL) as fake:
        gateway = Gateway(fake.url, MODEL, KEY)
        app = create_app(store, [person("one")], gateway, mode="agent", embedded_worker=False)
        with TestClient(app) as client:
            assert client.get("/health/ready").status_code == 503
    assert fake.model_auth == [False] and not fake.requests


def test_disabled_tools():
    class Text:
        def complete(self, messages, *, max_tokens, **tools):
            assert messages[-1]["role"] == "user" and not tools and max_tokens == 512
            return Completion('{"name":"execute","arguments":{"cmd":"unused"}}', None, None, "stop")

    job = {"mode": "local", "prompt": "read /memories/report.txt@1", "approved": None}
    reply, usage, attempts = invoke(job, [], Text(), lambda _: pytest.fail("read a document"))
    assert reply.startswith('{"name":"execute"')
    assert usage is None and attempts == 0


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
        if "authorization" not in req.headers:
            return httpx.Response(401, json={"error": {"message": "key required"}})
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

    gateway = Gateway("http://127.0.0.1/v1", "chat", KEY, transport=httpx.MockTransport(respond))
    owner = person(uuid4().hex)
    app = create_app(store, [owner], gateway, mode="local", embedded_worker=False)
    with TestClient(app, headers=auth(owner)) as c:
        assert c.get("/health/ready").json()["mode"] == "local"
        sid = c.post("/sessions").json()["id"]
        rid = c.post(
            f"/sessions/{sid}/runs", headers={"Idempotency-Key": "local"}, json={"prompt": "hello"}
        ).json()["id"]
        assert Worker(store, gateway, "local").once()
        final = c.get(f"/runs/{rid}").json()
        if finish == "stop":
            assert final["result"] == "answer"
        else:
            assert final["status"] == "failed" and final["result"] is None
            assert final["error"] == "truncated"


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
        "http://127.0.0.1/v1", "chat", KEY, transport=httpx.MockTransport(calls.append)
    )
    assert Worker(store, gateway, "local").once()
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
        "execute_tool",
        "invoke_agent",
    }
    encoded = "".join(s.to_json() for s in spans)
    assert sid in encoded and rid in encoded
    for secret in (text, path, p.token.get_secret_value()):
        assert secret not in encoded
    provider.shutdown()


DOC = "Meeting at 10:30."
NOTE = '{"path": "/memories/note.txt", "version": 1}'
USAGE = {"prompt_tokens": 30, "completion_tokens": 5, "total_tokens": 35}


def agent_job(prompt="What does my note say?"):
    return {"mode": "agent", "prompt": prompt, "approved": None}


@pytest.mark.parametrize(
    "arguments,code,echo",
    [
        ('{"path": "/etc/passwd", "version": 1}', "pattern:#/path", None),
        (
            '{"path": "/memories/note.txt", "version": 1, "mode": "everything"}',
            "additionalProperties:#",
            None,
        ),
        ('{"path": "/memories/note.txt", "version": 1.0}', "type:#/version", None),
        ('{"path": "/memories/note.txt\\n", "version": 1}', "pattern:#/path", None),
        (
            '{"path": "/memories/a.txt", "path": "/memories/note.txt", "version": 1}',
            "not_object",
            "{}",
        ),
        ('{"path": "/memories/note.txt", "version": NaN}', "not_object", "{}"),
        ('{"path": "/memories/note.txt", ', "not_object", "{}"),
        ("{}", "required:#", "{}"),
        ('["/memories/note.txt", 1]', "not_object", "{}"),
    ],
)
def test_invalid_arguments_retry_then_fail(arguments, code, echo):
    renewals = []
    replies = [tool_call(arguments, usage=USAGE, pieces=3) for _ in range(4)]
    with FakeInference(KEY, MODEL, replies) as fake:
        gateway = Gateway(fake.url, MODEL, KEY)
        with pytest.raises(GatewayError, match="invalid_arguments") as caught:
            invoke(
                agent_job(), [], gateway, lambda _: pytest.fail("ran"), lambda: renewals.append(1)
            )
    assert caught.value.usage == 3 * USAGE["total_tokens"]
    assert len(fake.requests) == 3 and len(renewals) == 3
    for attempt, request in enumerate(fake.requests):
        assert request["max_tokens"] == 1024 and request["tool_choice"] == "auto"
        messages = request["messages"]
        assert len(messages) == 2 + 2 * attempt
        for assistant, result in zip(messages[2::2], messages[3::2], strict=True):
            (call,) = assistant["tool_calls"]
            assert call["id"] == "call-1" == result["tool_call_id"]
            assert isinstance(json.loads(call["function"]["arguments"]), dict)
            if echo:
                assert call["function"]["arguments"] == echo
            assert code in result["content"] and "corrected read_document call" in result["content"]
            for value in ("/etc/passwd", "mode", "everything", "note.txt"):
                assert value not in result["content"]
            assert result.keys() == {"role", "tool_call_id", "content"}


def test_unknown_tool_is_invalid_and_a_second_attempt_can_succeed():
    replies = [tool_call(NOTE, name="execute", usage=USAGE), tool_call(NOTE, usage=USAGE)]
    with FakeInference(KEY, MODEL, replies) as fake:
        gateway = Gateway(fake.url, MODEL, KEY)
        proposal, usage, attempts = invoke(agent_job(), [], gateway, lambda _: pytest.fail("ran"))
    assert proposal == {
        "id": proposal["id"],
        "name": "read_document",
        "path": "/memories/note.txt",
        "version": 1,
        "policy": "read-v1",
    }
    assert proposal["id"] != "call-1" and str(UUID(proposal["id"])) == proposal["id"]
    assert (usage, attempts, len(fake.requests)) == (70, 2, 2)
    assert "unknown_tool" in fake.requests[1]["messages"][-1]["content"]


def test_text_answer_without_a_call_succeeds():
    with FakeInference(KEY, MODEL, [text("No document is needed.")]) as fake:
        reply = invoke(agent_job("Hello"), [], Gateway(fake.url, MODEL, KEY), None)
    assert reply == ("No document is needed.", None, 1)


def test_matching_answer_can_succeed_without_reading_the_document(store):
    owner = (uuid4().hex, "reader")
    store.put_memory(owner, "/memories/note.txt", DOC, 0)
    prompt = "Read /memories/note.txt version 1 and return the contents."
    run = store.enqueue(owner, store.create_session(owner), "guess", prompt, "agent")
    with FakeInference(KEY, MODEL, [text(DOC)]) as fake:
        assert Worker(store, Gateway(fake.url, MODEL, KEY), "agent").once()
    assert len(fake.requests) == 1
    assert DOC not in json.dumps(fake.requests[0]["messages"])
    assert store.get_run(owner, run)["result"] == DOC
    assert [e["kind"] for e in store.events(owner, run)] == [
        "run.queued",
        "run.claimed",
        "run.succeeded",
    ]


def test_agent_run_is_approved_and_resumed_by_a_new_worker(store, monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from polyagent_runtime import telemetry

    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry, "_tracer", provider.get_tracer("test"))
    name = uuid4().hex
    path = f"/memories/{name}.txt"
    arguments = json.dumps({"path": path, "version": 1})
    prompt = "Summarise note " + name
    answer = "Your note says: " + DOC
    p = person(uuid4().hex, approve=True, id="reader-laptop")
    replies = [tool_call(arguments, content="", usage=USAGE, pieces=4), text(answer, usage=USAGE)]
    with FakeInference(KEY, MODEL, replies) as fake:
        gateway = Gateway(fake.url, MODEL, KEY)
        app = create_app(store, [p], gateway, mode="agent", embedded_worker=False)
        with TestClient(app, headers=auth(p)) as c:
            assert c.get("/health/ready").json()["mode"] == "agent"
            sid = c.post("/sessions").json()["id"]
            c.put(path, json={"content": DOC, "if_version": 0}).raise_for_status()
            rid = c.post(
                f"/sessions/{sid}/runs", json={"prompt": prompt}, headers={"Idempotency-Key": "a"}
            ).json()["id"]
            assert Worker(store, gateway, "agent").once()
            waiting = c.get(f"/runs/{rid}").json()
            assert waiting["status"] == "awaiting_approval"
            approval = waiting["approval"]
            assert {k: approval["call"][k] for k in ("name", "path", "version")} == {
                "name": "read_document",
                "path": path,
                "version": 1,
            }
            assert approval["call"]["id"] != "call-1"
            assert len(fake.requests) == 1
            c.post(
                f"/approvals/{approval['id']}/decision",
                json={"digest": approval["digest"], "approve": True},
            ).raise_for_status()
            # A different worker process would hold only the database and its own gateway.
            assert Worker(Store(store.dsn), Gateway(fake.url, MODEL, KEY), "agent").once()
            final = c.get(f"/runs/{rid}").json()
            events = {e["kind"]: e["data"] for e in store.events(p.owner, rid)}
    assert final["status"] == "succeeded" and DOC in final["result"]
    assert len(fake.requests) == 2
    first, follow_up = fake.requests
    for request in fake.requests:
        assert request["tools"] == [TOOL] and request["parallel_tool_calls"] is False
    assert first["tool_choice"] == "auto" and follow_up["tool_choice"] == "none"
    call_id = approval["call"]["id"]
    assert follow_up["messages"][:2] == first["messages"]
    assert follow_up["messages"][2:] == [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "read_document", "arguments": arguments},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "content": DOC},
    ]
    assert events["approval.requested"]["usage"] == 35
    assert events["approval.requested"]["attempts"] == 1
    assert events["approval.granted"]["by"] == "reader-laptop"
    assert events["approval.granted"]["basis"] == "approve_flag"
    assert events["tool.completed"]["call_id"] == call_id
    assert events["run.succeeded"] == {"result": answer, "usage": 35}
    spans = exporter.get_finished_spans()
    chats = [s for s in spans if s.name == "chat"]
    assert len(chats) == len(fake.requests) == 2
    assert [s.attributes["runtime.total_tokens"] for s in chats] == [35, 35]
    assert [s.attributes["gen_ai.tool.call.id"] for s in spans if s.name == "execute_tool"] == [
        call_id
    ]
    assert any(s.attributes.get("runtime.attempts") == 1 for s in chats)
    assert {tuple(s.attributes.get("gen_ai.response.finish_reasons", ())) for s in chats} >= {
        ("tool_calls",),
        ("stop",),
    }
    encoded = "".join(s.to_json() for s in spans)
    for private in (DOC, path, name, arguments, prompt, KEY, p.token.get_secret_value()):
        assert private not in encoded
    provider.shutdown()


def test_strict_rejected_fails_visibly(store):
    owner = (uuid4().hex, "sam")
    sid = store.create_session(owner)
    rid = store.enqueue(owner, sid, "strict", "What does my note say?", "agent")
    with FakeInference(KEY, MODEL, [STRICT_REJECTED, text("fallback")]) as fake:
        worker = Worker(store, Gateway(fake.url, MODEL, KEY), "agent")
        assert worker.once()
        assert not worker.once()
    assert store.get_run(owner, rid)["status"] == "failed"
    assert store.events(owner, rid)[-1]["data"] == {"error": "strict_unsupported", "usage": None}
    (request,) = fake.requests
    assert request["tools"][0]["function"]["strict"] is True


def test_usage_of_failed_proposals_is_recorded(store):
    owner = (uuid4().hex, "sam")
    sid = store.create_session(owner)
    rid = store.enqueue(owner, sid, "usage", "Read it", "agent")
    replies = [tool_call("{}", usage=USAGE) for _ in range(3)]
    with FakeInference(KEY, MODEL, replies) as fake:
        assert Worker(store, Gateway(fake.url, MODEL, KEY), "agent").once()
    assert store.events(owner, rid)[-1]["data"] == {"error": "invalid_arguments", "usage": 105}


@pytest.mark.parametrize(
    "reply,error",
    [
        (tool_call(NOTE, finish="length", usage=USAGE), "truncated"),
        (tool_call(NOTE, usage=USAGE), "not_found"),
        (tool_call(NOTE.replace("1", "2"), usage=USAGE), "conflict"),
    ],
)
def test_failed_proposal_keeps_reported_total(store, reply, error):
    owner = (uuid4().hex, "sam")
    if error == "conflict":
        store.put_memory(owner, "/memories/note.txt", DOC, 0)
    run = store.enqueue(owner, store.create_session(owner), "fail", "Read", "agent")
    with FakeInference(KEY, MODEL, [reply]) as fake:
        assert Worker(store, Gateway(fake.url, MODEL, KEY), "agent").once()
    assert store.events(owner, run)[-1]["data"] == {"error": error, "usage": 35}


@pytest.mark.parametrize(
    "more,kind",
    [
        ([tool_call("{}"), tool_call("{}")], "run.failed"),
        ([STRICT_REJECTED], "run.failed"),
        ([text("No read needed")], "run.succeeded"),
        ([tool_call(NOTE)], "approval.requested"),
    ],
)
def test_partial_usage_survives_retries(store, more, kind):
    owner = (uuid4().hex, "sam")
    store.put_memory(owner, "/memories/note.txt", DOC, 0)
    run = store.enqueue(owner, store.create_session(owner), "mixed", "Read", "agent")
    with FakeInference(KEY, MODEL, [tool_call("{}", usage=USAGE), *more]) as fake:
        assert Worker(store, Gateway(fake.url, MODEL, KEY), "agent").once()
    event = store.events(owner, run)[-1]
    assert event["kind"] == kind
    assert event["data"]["usage"] == 35 and event["data"]["usage_partial"] is True
    if kind == "approval.requested":
        store.cancel(owner, run)


def test_follow_up_cannot_propose_another_read(store):
    owner = (uuid4().hex, "sam")
    store.put_memory(owner, "/memories/note.txt", DOC, 0)
    run = store.enqueue(owner, store.create_session(owner), "second", "Read", "agent")
    with FakeInference(KEY, MODEL, [tool_call(NOTE, usage=USAGE)] * 2) as fake:
        worker = Worker(store, Gateway(fake.url, MODEL, KEY), "agent")
        assert worker.once()
        approval = store.get_run(owner, run)["approval"]
        store.decide(owner, approval["id"], approval["digest"], True, by="reader")
        assert worker.once()
        assert not worker.once()
    assert [r["tool_choice"] for r in fake.requests] == ["auto", "none"]
    events = store.events(owner, run)
    assert [e["kind"] for e in events].count("tool.completed") == 1
    assert events[-1]["kind"] == "run.failed"
    assert events[-1]["data"] == {"error": "unexpected_tool_call", "usage": 35}


def test_wrong_mode_worker_leaves_run_queued(store):
    owner = (uuid4().hex, "sam")
    sid = store.create_session(owner)
    rid = store.enqueue(owner, sid, "mode", "hello", "agent")
    calls = []
    try:
        gateway = Gateway(
            "http://127.0.0.1/v1", "chat", KEY, transport=httpx.MockTransport(calls.append)
        )
        for worker in (Worker(store, None), Worker(store, gateway, "local")):
            assert not worker.once()
        assert not calls
        assert store.get_run(owner, rid)["status"] == "queued"
        assert [e["kind"] for e in store.events(owner, rid)] == ["run.queued"]
    finally:
        store.cancel(owner, rid)
    for mode, endpoint in (("agent", None), ("demo", gateway), ("other", gateway)):
        with pytest.raises(ValueError):
            Worker(store, endpoint, mode)


def test_otlp_endpoint_follows_the_model_address_rule(monkeypatch):
    from polyagent_runtime import telemetry

    monkeypatch.setattr(telemetry, "_tracer", telemetry._tracer)
    monkeypatch.setenv("RUNTIME_TRACE", "otlp")
    for url in (
        "http://127.0.0.1:4318/v1/traces",
        "http://[::1]:4318/v1/traces",
        "http://jaeger:4318/v1/traces",
        "https://collector.example/v1/traces",
    ):
        monkeypatch.setenv("RUNTIME_OTLP_ENDPOINT", url)
        telemetry.configure_tracing().shutdown()
    for url in (
        "http://collector.example:4318/v1/traces",
        "http://192.0.2.1:4318/v1/traces",
        "https://reader@collector.example/v1/traces",
        "https://collector.example/v1/traces?tenant=1",
        "ftp://jaeger/v1/traces",
        "",
    ):
        monkeypatch.setenv("RUNTIME_OTLP_ENDPOINT", url)
        with pytest.raises(ValueError, match="invalid_otlp_endpoint"):
            telemetry.configure_tracing()
    # The CLI stops before it serves or claims anything and does not echo the address.
    refused = "http://collector.example:4318/v1/traces"
    stopped = subprocess.run(
        [sys.executable, "-c", "from polyagent_runtime.cli import main; main()", "once"],
        env={
            **os.environ,
            "DATABASE_URL": "host=/nonexistent dbname=unused",
            "RUNTIME_MODE": "demo",
            "RUNTIME_TRACE": "otlp",
            "RUNTIME_OTLP_ENDPOINT": refused,
        },
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert stopped.returncode == 1 and not stopped.stdout
    assert stopped.stderr.strip() == "Tracing setup failed (invalid_otlp_endpoint)"


def test_sequential_reads_rebuild_context_and_interrupt_again(store):
    p = person(uuid4().hex, approve=True)
    other = NOTE.replace("note.txt", "other.txt")
    replies = [
        tool_call(NOTE, usage=USAGE),
        tool_call("{}", usage=USAGE),
        tool_call(other, usage=USAGE),
        text("Both approved", usage=USAGE),
    ]
    with FakeInference(KEY, MODEL, replies) as fake:
        gateway = Gateway(fake.url, MODEL, KEY)
        app = create_app(store, [p], gateway, mode="agent", embedded_worker=False)
        with TestClient(app, headers=auth(p)) as c:
            sid = c.post("/sessions").json()["id"]
            for name in ["note", "other"]:
                c.put(
                    f"/memories/{name}.txt", json={"content": name, "if_version": 0}
                ).raise_for_status()
            url = f"/sessions/{sid}/runs"
            headers = {"Idempotency-Key": "both"}
            body = {"prompt": "compare"}
            for bad in [False, 0, 9, 1.0]:
                assert (
                    c.post(url, json={**body, "max_tool_calls": bad}, headers=headers).status_code
                    == 422
                )
            start = {**body, "max_tool_calls": 2}
            rid = c.post(url, json=start, headers=headers).raise_for_status().json()["id"]
            assert c.post(url, json=body, headers=headers).status_code == 409
            assert c.post(url, json=start, headers=headers).json()["id"] == rid
            ids = []
            for step, arguments in enumerate([NOTE, other], 1):
                assert Worker(Store(store.dsn), gateway, "agent").once()
                approval = c.get(f"/runs/{rid}").json()["approval"]
                assert approval["step"] == step and approval["effect"] == "read"
                assert approval["call"]["path"] == json.loads(arguments)["path"]
                ids.append(approval["call"]["id"])
                assert not Worker(store, gateway, "agent").once()
                assert (
                    sum(e["kind"] == "tool.completed" for e in store.events(p.owner, rid))
                    == step - 1
                )
                if step == 2:
                    store.put_memory(p.owner, "/memories/note.txt", "changed", 1)
                c.post(
                    f"/approvals/{approval['id']}/decision",
                    json={"digest": approval["digest"], "approve": True},
                ).raise_for_status()
            assert Worker(Store(store.dsn), gateway, "agent").once()
            assert c.get(f"/runs/{rid}").json()["result"] == "Both approved"
    assert ids[0] != ids[1]
    assert [r["tool_choice"] for r in fake.requests] == ["auto", "auto", "auto", "none"]
    assert all(r["parallel_tool_calls"] is False and r["tools"] == [TOOL] for r in fake.requests)
    final = fake.requests[-1]["messages"]
    assert fake.requests[1]["messages"] == final[:-2]
    assert [(m["tool_call_id"], m["content"]) for m in final if m["role"] == "tool"] == list(
        zip(ids, ["note", "other"], strict=True)
    )
    proposals = [e["data"] for e in store.events(p.owner, rid) if e["kind"] == "approval.requested"]
    assert [(r["attempts"], r["usage"]) for r in proposals] == [(1, 35), (2, 70)]


@pytest.mark.parametrize("observed", [[], ["a"], ["a", "a"], ["a", "b"]])
def test_required_reads_are_checked_against_this_run(store, observed):
    p = person(uuid4().hex, approve=True)
    documents = {n: {"path": f"/memories/{n}.txt", "version": 1} for n in ("a", "b")}
    replies = [tool_call(json.dumps(documents[n]), usage=USAGE) for n in observed]
    replies.append(text("a b", usage=USAGE))
    with FakeInference(KEY, MODEL, replies) as fake:
        gateway = Gateway(fake.url, MODEL, KEY)
        app = create_app(store, [p], gateway, mode="agent", embedded_worker=False)
        with TestClient(app, headers=auth(p)) as client:
            sid = client.post("/sessions").json()["id"]
            for name, doc in documents.items():
                store.put_memory(p.owner, doc["path"], "private test letter " + name, 0)
            headers = {"Idempotency-Key": "read-task"}
            url = f"/sessions/{sid}/runs"
            required = list(documents.values())
            task = {
                "prompt": "Give the two letters",
                "max_tool_calls": 2,
                "required_reads": required,
            }
            for change in (
                {"max_tool_calls": 1},
                {"required_reads": [documents["a"], documents["a"]]},
                {"required_reads": [{**documents["a"], "version": True}]},
                {"required_reads": [{**documents["a"], "path": "/etc/config"}]},
            ):
                assert client.post(url, headers=headers, json={**task, **change}).status_code == 422
            run = client.post(url, headers=headers, json=task).raise_for_status().json()["id"]
            assert (
                client.post(url, headers=headers, json={**task, "required_reads": []}).status_code
                == 409
            )
            for _ in observed:
                assert Worker(Store(store.dsn), gateway, "agent").once()
                proposal = client.get(f"/runs/{run}").json()["approval"]
                store.decide(p.owner, proposal["id"], proposal["digest"], True, "reader")
            assert Worker(Store(store.dsn), gateway, "agent").once()
            state = client.get(f"/runs/{run}").json()
            assert (
                "/memories/a.txt@1, /memories/b.txt@1"
                in fake.requests[0]["messages"][-1]["content"]
            )
            assert [r["path"] for r in state["reads"]["completed"]] == [
                documents[name]["path"] for name in observed
            ]
            assert "private test letter" not in json.dumps(state)
            assert state["reads"]["required"] == required
            missing = [doc for name, doc in documents.items() if name not in observed]
            assert state["reads"]["missing"] == missing
            if missing:
                assert state["status"] == "failed" and state["error"] == "required_read_missing"
                assert state["result"] is None and store.history(p.owner, sid, "agent") == []
                assert store.events(p.owner, run)[-1]["data"]["usage"] == 35
            else:
                assert state["status"] == "succeeded" and state["result"] == "a b"


def test_worker_expires_an_unattended_step_without_calling_a_model(store):
    owner = (uuid4().hex, "alex")
    sid = store.create_session(owner)
    path = "/memories/test.txt"
    store.put_memory(owner, path, "before", 0)
    run = store.enqueue(owner, sid, "task", "compare", "agent", max_tool_calls=2)
    first = {"id": "a", "name": "read_document", "path": path, "version": 1, "policy": "read-v1"}
    proposer = store.claim("proposer", 60, "agent")
    store.request_approval(run, proposer["generation"], first, 60)
    grant = store.get_run(owner, run)["approval"]
    store.decide(owner, grant["id"], grant["digest"], True, "user")
    reader = store.claim("reader", 60, "agent")
    store.execute_read(run, reader["generation"], first)
    store.request_approval(run, reader["generation"], {**first, "id": "b"}, 1)
    pending = store.get_run(owner, run)["approval"]
    with FakeInference(KEY, MODEL, []) as fake:
        timer = Worker(store, Gateway(fake.url, MODEL, KEY), "agent")
        time.sleep(1.05)
        assert timer.once()
        assert not timer.once()
        assert not fake.requests
    state = store.get_run(owner, run)
    assert state["status"] == "cancelled" and state["approval"] is None
    assert [row["call_id"] for row in state["reads"]["completed"]] == ["a"]
    expiry = store.events(owner, run)[-1]
    assert expiry["kind"] == "approval.expired" and expiry["actor"] == timer.identity
    assert expiry["data"] == {"id": pending["id"], "digest": pending["digest"], "basis": "deadline"}


@pytest.mark.parametrize(
    "limits,first_usage,expected,sent",
    [
        ({"requests": 1}, USAGE, "request_limit", 1),
        ({"tokens": 8191}, USAGE, "token_limit", 0),
        ({"tokens": 8226}, USAGE, "token_limit", 1),
        ({"tokens": 8227}, USAGE, None, 2),
        ({"tokens": 8227}, None, "token_limit", 1),
    ],
)
def test_corrections_consume_the_same_budget(store, limits, first_usage, expected, sent):
    p = person(uuid4().hex)
    with FakeInference(
        KEY, MODEL, [tool_call("{}", usage=first_usage), text("ok", usage=USAGE)]
    ) as fake:
        gateway = Gateway(fake.url, MODEL, KEY)
        app = create_app(store, [p], gateway, mode="agent", embedded_worker=False)
        with TestClient(app, headers=auth(p)) as c:
            sid = c.post("/sessions").json()["id"]
            url = f"/sessions/{sid}/runs"
            headers = {"Idempotency-Key": "budget"}
            body = {"prompt": "hello", "limits": limits}
            for bad in [{"tokens": True}, {"requests": 33}, {"seconds": -1}, {"other": 1}]:
                assert c.post(url, headers=headers, json={**body, "limits": bad}).status_code == 422
            run = c.post(url, headers=headers, json=body).raise_for_status().json()["id"]
            assert Worker(store, gateway, "agent").once()
            assert not Worker(store, gateway, "agent").once()
            state = c.get(f"/runs/{run}").json()
            assert c.post(url, headers=headers, json=body).json()["id"] == run
            assert c.post(url, headers=headers, json={"prompt": "hello"}).status_code == 409
    assert state["error"] == expected
    assert state["status"] == ("failed" if expected else "succeeded")
    usage = state["model_usage"]
    assert len(fake.requests) == usage["requests"] == sent
    assert usage["reported_tokens"] == (35 * sent if first_usage and sent else None)
    assert usage["reserved_tokens"] == (0 if first_usage else 8192)
    assert usage["unreported"] == int(first_usage is None)
    assert usage["pending"] == 0
    if expected:
        assert [e["kind"] for e in store.events(p.owner, run)[-2:]] == [
            "limit.exceeded",
            "run.failed",
        ]


def test_attempt_detail_after_correction_and_missing_total(store):
    owner = (uuid4().hex, "alex")
    run = store.enqueue(owner, store.create_session(owner), "cached", "question", "agent")
    replies = [
        tool_call("{}", usage={**USAGE, "prompt_tokens_details": {"cached_tokens": 0}}),
        tool_call("{}", usage={"prompt_tokens": 30, "completion_tokens": 5}),
        text("ok", usage={**USAGE, "prompt_tokens_details": {"cached_tokens": 12}}),
    ]
    with FakeInference(KEY, MODEL, replies) as fake:
        assert Worker(store, Gateway(fake.url, MODEL, KEY), "agent").once()
    state = store.get_run(owner, run)
    assert state["status"] == "succeeded"
    assert state["model_usage"] == {
        "requests": 3,
        "reported_tokens": 70,
        "pending": 0,
        "unreported": 1,
        "reserved_tokens": 8192,
    }
    assert state["model_attempts"] == [
        {
            "attempt": i,
            "generation": 1,
            "state": "settled",
            "prompt_tokens": 30,
            "completion_tokens": 5,
            "cached_tokens": cached,
            "reported_tokens": total,
            "policy_seq": None,
            "invalid_detail": False,
        }
        for i, (cached, total) in enumerate([(0, 35), (None, None), (12, 35)], 1)
    ]


def test_late_answer_cannot_complete_the_run(store):
    owner = (uuid4().hex, "alex")
    sid = store.create_session(owner)
    run = store.enqueue(owner, sid, "slow", "question", "local", limits=Limits(seconds=1))

    class SlowModel(Gateway):
        def complete(self, *args, **kwargs):
            time.sleep(1.1)
            return Completion("late", None, 13, "stop")

    assert Worker(store, SlowModel("http://127.0.0.1:4000/v1", MODEL, KEY), "local").once()
    state = store.get_run(owner, run)
    assert state["error"] == "time_limit" and state["result"] is None
    assert state["model_usage"]["reported_tokens"] == 13
    assert store.events(owner, run)[-2]["kind"] == "limit.exceeded"


def test_report_above_run_budget_is_retained(store):
    owner = (uuid4().hex, "alex")
    run = store.enqueue(
        owner, store.create_session(owner), "k", "q", "local", limits=Limits(tokens=8192)
    )
    usage = {**USAGE, "prompt_tokens": 8190, "total_tokens": 8195}
    with FakeInference(KEY, MODEL, [text("oversized", usage=usage)]) as fake:
        assert Worker(store, Gateway(fake.url, MODEL, KEY), "local").once()
    state = store.get_run(owner, run)
    assert state["error"] == "token_limit"
    assert state["model_usage"]["reported_tokens"] == 8195
    assert state["model_usage"]["reserved_tokens"] == 0


def test_inbox_is_independent_of_replay_and_recipient(store):
    from concurrent.futures import ThreadPoolExecutor

    tenant = uuid4().hex
    author = person(tenant, id="desktop")
    other = person(tenant, id="second")
    foreign = person(uuid4().hex, id=author.id)
    people = [author, other, foreign]
    with TestClient(create_app(store, people, embedded_worker=False), headers=auth(author)) as c:
        sid = c.post("/sessions").json()["id"]
        route = f"/sessions/{sid}/runs"
        submit = {"json": {"prompt": "hello"}, "headers": {"Idempotency-Key": "first"}}
        first = c.post(route, **submit).raise_for_status().json()["id"]
        assert c.post(route, **submit).json()["id"] == first
        changed = {**auth(other), **submit["headers"]}
        assert c.post(route, json=submit["json"], headers=changed).status_code == 409
        assert c.get("/inbox").json()["items"] == []
        url = f"/runs/{first}"
        initial = store.events(author.owner, first)[0]
        assert c.post(url + "/receipt", json={"event_id": initial["id"]}).status_code == 409
        assert Worker(store, None).once()
        stream = c.get(url + "/events", headers={"Last-Event-ID": str(initial["seq"])})
        last = json.loads(stream.text.split("data: ")[-1])
        assert last["kind"] == "run.succeeded" and last["data"]["result"] == "Demo echo: hello"
        assert not c.get(url + "/events", headers={"Last-Event-ID": str(last["seq"])}).text
        assert c.get(url).json()["delivery"] == {"recipient": "desktop", "receipt": None}
        assert c.get(url).json()["result_origin"] == "demo"

    # The same named recipient can reconnect with a rotated bearer token.
    fresh = person(tenant, id=author.id)
    app = create_app(Store(store.dsn), [fresh, other, foreign], embedded_worker=False)
    with TestClient(app, headers=auth(fresh)) as c:
        second = c.post(route, headers={"Idempotency-Key": "second"}, json=submit["json"]).json()
        cancel = "/runs/" + second["id"]
        assert c.post(cancel + "/cancel").status_code == 204
        assert c.get("/inbox", headers=auth(author)).status_code == 401
        for p in (other, foreign):
            assert c.get("/inbox", headers=auth(p)).json()["items"] == []
        assert c.get("/inbox?limit=101").status_code == 422
        page = c.get("/inbox?limit=1").json()
        assert len(page["items"]) == 1 and page["next"] == page["items"][0]["id"]
        more = c.get("/inbox", params={"after": page["next"]}).json()
        assert more["next"] is None
        assert {r["id"] for r in page["items"] + more["items"]} == {first, second["id"]}
        data = {"event_id": last["id"]}
        assert c.post(url + "/receipt", json=data, headers=auth(other)).status_code == 403
        assert c.post(url + "/receipt", json=data, headers=auth(foreign)).status_code == 404
        assert c.post(cancel + "/receipt", json=data).status_code == 409
        assert c.post(url + "/receipt", json={"event_id": initial["id"]}).status_code == 409
        before = c.get(url + "/events").text
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda _: c.post(url + "/receipt", json=data), range(2)))
        assert [r.status_code for r in replies] == [204, 204]
        receipt = c.get(url).json()["delivery"]["receipt"]
        assert receipt["event_id"] == last["id"] and receipt["received_at"]
        assert c.post(url + "/receipt", json=data).status_code == 204
        assert receipt == c.get(url).json()["delivery"]["receipt"]
        assert c.get(url + "/events").text == before
        assert [r["id"] for r in c.get("/inbox").json()["items"]] == [second["id"]]
        event = store.events(author.owner, second["id"])[-1]
        assert c.post(cancel + "/receipt", json={"event_id": event["id"]}).status_code == 204
        assert not c.get("/inbox").json()["items"]


def test_answer_is_bound_to_submitter_and_does_not_authorize_the_following_read(store):
    from concurrent.futures import ThreadPoolExecutor

    user = person(uuid4().hex)
    reviewer = person(user.tenant, approve=True)
    outsider = person(user.tenant, user="other")
    question = "Which of the two notes?"
    reply = "Use the note, please."
    replies = [
        tool_call(json.dumps({"question": question}), name="ask_user", usage=USAGE),
        tool_call(NOTE, usage=USAGE),
        text("OK", usage=USAGE),
    ]
    with FakeInference(KEY, MODEL, replies) as fake:
        gateway = Gateway(fake.url, MODEL, KEY)

        def app():
            return create_app(
                Store(store.dsn),
                [user, reviewer, outsider],
                gateway,
                mode="agent",
                embedded_worker=False,
            )

        def work():
            return Worker(Store(store.dsn), gateway, "agent").once()

        with TestClient(app(), headers=auth(user)) as c:
            sid = c.post("/sessions").json()["id"]
            c.put(
                "/memories/note.txt", json={"if_version": 0, "content": "kept-private-until-grant"}
            ).raise_for_status()
            start = f"/sessions/{sid}/runs"
            headers = {"Idempotency-Key": "question"}
            body = {"prompt": "Find my document", "max_tool_calls": 2, "allow_questions": True}
            rid = c.post(start, json=body, headers=headers).raise_for_status().json()["id"]
            assert (
                c.post(start, json={**body, "allow_questions": False}, headers=headers).status_code
                == 409
            )
            assert work() and not work()
            url = "/runs/" + rid
            state = c.get(url).json()
            assert state["status"] == "awaiting_input" and state["approval"] is None
            q = state["question"]
            assert q["call"]["args"] == {"question": question} and q["step"] == 1
            endpoint = f"/questions/{q['id']}/answer"
            response = {"digest": q["digest"], "text": reply}

            def decision(a):
                return c.post(
                    "/approvals/" + a["id"] + "/decision",
                    headers=auth(reviewer),
                    json={"digest": a["digest"], "approve": True},
                )

            assert decision(q).status_code == 409
            assert c.post(endpoint, json=response, headers=auth(reviewer)).status_code == 403
            assert c.post(endpoint, json=response, headers=auth(outsider)).status_code == 404
            assert c.post(endpoint, json={**response, "digest": "f" * 64}).status_code == 409
            for invalid in (" ", "password=example", "z" * 2049):
                assert c.post(endpoint, json={**response, "text": invalid}).status_code == 422
            tag = {"id": uuid4().hex}
            assert c.post(url + "/pause", json=tag).status_code == 200
            assert c.post(endpoint, json=response).status_code == 409
            assert len(fake.requests) == 1
        with TestClient(app(), headers=auth(user)) as c:
            assert c.post(url + "/resume", json=tag).status_code == 204
            assert c.get(url).json()["question"] == q
            with ThreadPoolExecutor(max_workers=2) as pool:
                writes = [pool.submit(c.post, endpoint, json=response) for _ in range(2)]
                assert all(f.result().status_code == 204 for f in writes)
            assert c.post(endpoint, json={**response, "text": "Changed."}).status_code == 409
            assert work() and not work()
            a = c.get(url).json()["approval"]
            assert a["call"]["name"] == "read_document" and a["step"] == 2
            es = store.events(user.owner, rid)
            assert not any(e["kind"] == "approval.granted" for e in es)
            assert "kept-private-until-grant" not in str(fake.requests)
            assert c.post(endpoint, json=response).status_code == 204
            assert c.get(url).json()["approval"] == a
            assert decision(a).status_code == 204
            assert work()
            assert c.get(url).json()["status"] == "succeeded"
            assert c.post(endpoint, json=response).status_code == 204
            assert len(fake.requests) == 3
            names = [tool["function"]["name"] for tool in fake.requests[0]["tools"]]
            assert names == ["read_document", "ask_user"]
            assert [r["tool_choice"] for r in fake.requests] == ["auto", "auto", "none"]
            assert all(r["parallel_tool_calls"] is False for r in fake.requests)
            for sent in fake.requests[1:]:
                replies = [m for m in sent["messages"] if m["role"] == "tool"]
                assert replies[0] == {
                    "role": "tool",
                    "tool_call_id": q["call"]["id"],
                    "content": reply,
                }
            assert replies[1]["content"] == "kept-private-until-grant"
            kinds = [e["kind"] for e in store.events(user.owner, rid)]
            assert kinds.count("input.answered") == kinds.count("input.requested") == 1
            assert kinds.count("approval.granted") == kinds.count("approval.requested") == 1
            assert kinds.index("input.answered") < kinds.index("approval.requested")


def test_unanswered_question_expires_and_cannot_be_used_as_a_read(store):
    from polyagent_runtime.storage import QUESTION_POLICY, StorageError

    p = person(uuid4().hex)
    sid = store.create_session(p.owner)
    run = store.enqueue(p.owner, sid, "new", "read", "agent", allow_questions=True, recipient=p.id)
    claimed = store.claim("first", 60, "agent")
    question = {
        "id": "call-question",
        "name": "ask_user",
        "policy": QUESTION_POLICY,
        "args": {"question": "Which note?"},
    }
    store.request_approval(run, claimed["generation"], question, 1)
    q = store.get_run(p.owner, run)["question"]
    with pytest.raises(StorageError, match="conflict"):
        store.revise(p.owner, q["id"], q["digest"], {"question": "Other?"}, "editor")
    time.sleep(1.1)
    with pytest.raises(StorageError, match="expired"):
        store.answer(p.owner, q["id"], q["digest"], "ok", p.id)
    assert store.expire_one("timer", "agent")
    assert store.get_run(p.owner, run)["status"] == "cancelled"
    events = store.events(p.owner, run)
    assert not any(
        e["kind"] in ("approval.granted", "input.answered", "tool.completed") for e in events
    )
    store.acknowledge(p.owner, run, p.id, events[-1]["id"])
    with pytest.raises(StorageError, match="conflict"):
        store.answer(p.owner, q["id"], q["digest"], "ok", p.id)


@pytest.mark.parametrize("enabled", [True, False])
def test_questions_never_enable_workspace_tools_or_run_without_opt_in(enabled):
    name = "workspace_list" if enabled else "ask_user"
    args = {"query": "", "offset": 0} if enabled else {"question": "Choose"}
    replies = [tool_call(json.dumps(args), name=name), text("skip")]
    with FakeInference(KEY, MODEL, replies) as fake:
        reply = invoke(
            {**agent_job(), "allow_questions": enabled}, [], Gateway(fake.url, MODEL, KEY), None
        )
        assert reply[0] == "skip" and reply[2] == 2
        assert all(name not in [t["function"]["name"] for t in r["tools"]] for r in fake.requests)
        assert "unknown_tool" in fake.requests[1]["messages"][-1]["content"]


@pytest.mark.parametrize("when", ["before", "after", "reclaim"])
def test_question_cancellation_or_worker_loss(store, when):
    p = person(uuid4().hex)
    sid = store.create_session(p.owner)
    rid = store.enqueue(
        p.owner, sid, "question", "choose", "agent", allow_questions=True, recipient=p.id
    )
    replies = [tool_call(json.dumps({"question": "Which colour?"}), name="ask_user"), text("green")]
    with FakeInference(KEY, MODEL, replies) as fake:
        gateway = Gateway(fake.url, MODEL, KEY)
        assert Worker(store, gateway, "agent").once()
        q = store.get_run(p.owner, rid)["question"]

        def send():
            return store.answer(p.owner, q["id"], q["digest"], "green", p.id)

        if when == "before":
            from polyagent_runtime.storage import StorageError

            store.cancel(p.owner, rid)
            with pytest.raises(StorageError, match="conflict"):
                send()
        else:
            send()
            if when == "after":
                store.cancel(p.owner, rid)
                send()
            else:
                first = store.claim("stale", 1, "agent")
                store.consume_answer(rid, first["generation"], first["approved"])
                time.sleep(1.1)
                assert Worker(Store(store.dsn), gateway, "agent").once()
                assert store.get_run(p.owner, rid)["result"] == "green"
                assert fake.requests[-1]["tool_choice"] == "none"
        assert not Worker(store, gateway, "agent").once()
        assert len(fake.requests) == (2 if when == "reclaim" else 1)
        kinds = [e["kind"] for e in store.events(p.owner, rid)]
        assert kinds.count("input.answered") == int(when != "before")
        assert kinds.count("tool.completed") == int(when == "reclaim")
        assert "approval.granted" not in kinds


def test_plan_confirmation_needs_approval_and_complete_replacement(store):
    caller = person(uuid4().hex)
    reviewer = person(caller.tenant, approve=True)
    owner = caller.owner
    sid = store.create_session(owner)
    plan = store.enqueue(owner, sid, "draft", "Check the result", "agent", planning=True)
    generation = store.claim("planner", 60, "agent")["generation"]
    draft = {"id": "check", "goal": "Compare results", "success": "Equal", "after": []}
    store.finish(plan, generation, json.dumps({"tasks": [draft]}), 5)
    with FakeInference(None, MODEL) as fake:
        gateway = Gateway(fake.url, MODEL, KEY)
        app = create_app(store, [caller, reviewer], gateway, mode="agent", embedded_worker=False)
        with TestClient(app) as client:
            route = f"/runs/{plan}"
            board = client.get(route + "/tasks", headers=auth(caller)).raise_for_status().json()
            edit = {
                "base": board["digest"],
                "requirements": {"goal": "Inspect the output"},
                "tasks": [
                    {
                        **draft,
                        "goal": "Check value",
                        "success": "Value matches reference",
                        "covers": ["goal"],
                    }
                ],
            }
            path = route + "/revisions"
            assert client.post(path, json=edit, headers=auth(caller)).status_code == 403
            assert (
                client.post(
                    path, json={**edit, "tasks": [draft]}, headers=auth(reviewer)
                ).status_code
                == 422
            )
            revision = (
                client.post(path, json=edit, headers=auth(reviewer)).raise_for_status().json()
            )
            updated = client.get(route + "/tasks", headers=auth(caller)).raise_for_status().json()
            assert updated["revision"] == revision and revision["by"] == reviewer.id
            assert updated["tasks"]["check"]["status"] == "ready"
            assert updated["draft"] == board["draft"] and not fake.requests


@pytest.mark.parametrize("changed", [None, "before", "after", "other", "retry"])
def test_role_scoped_verification_returns_only_selected_summaries(store, changed):
    lead = person(uuid4().hex, approve=True, id="lead")
    reader = person(lead.tenant, approve=True, id="reader")
    reviewer = person(lead.tenant, approve=True, id="reviewer")
    viewer = person(lead.tenant, id="viewer")
    other = person(uuid4().hex, approve=True, id="foreign")
    labels = ["source", "parallel", "join"]
    tasks = [
        {
            "id": k,
            "goal": "Inspect " + k,
            "success": "Check " + k,
            "after": labels[:2] if k == "join" else [],
            "covers": ["source"],
            "delegation": {
                "assignee": "lead" if k == "join" else "reader",
                "reviewer": "reviewer",
                "receive": ["source"] if k == "join" else [],
            },
        }
        for k in labels
    ]
    draft = {
        "tasks": [
            {
                "id": "step",
                "goal": "Unrelated proposal",
                "success": "Unrelated criterion",
                "after": [],
            }
        ]
    }
    with FakeInference(KEY, MODEL, [text(json.dumps(draft), usage=USAGE)]) as fake:
        gateway = Gateway(fake.url, MODEL, KEY)
        app = create_app(
            store,
            [lead, reader, reviewer, viewer, other],
            gateway,
            mode="agent",
            embedded_worker=False,
        )
        with TestClient(app, headers=auth(lead)) as c:
            sid = c.post("/sessions").json()["id"]
            route = f"/sessions/{sid}/runs"
            plan = (
                c.post(
                    route,
                    json={"planning": True, "prompt": "Original planning instruction"},
                    headers={"Idempotency-Key": "plan"},
                )
                .raise_for_status()
                .json()["id"]
            )
            assert Worker(store, gateway, "agent").once()
            root = f"/runs/{plan}"
            board = c.get(root + "/tasks").json()
            body = {
                "base": board["digest"],
                "requirements": {"source": "Inspect two independent sources and verify."},
                "tasks": tasks,
            }
            for role in ["foreign", "reader", "viewer"]:
                invalid = {**tasks[0], "delegation": {**tasks[0]["delegation"], "reviewer": role}}
                assert (
                    c.post(
                        root + "/revisions", json={**body, "tasks": [invalid, *tasks[1:]]}
                    ).status_code
                    == 422
                )
            rev = c.post(root + "/revisions", json=body).raise_for_status().json()
            completed = {}
            for t in tasks:
                k = t["id"]
                path = f"/memories/{k}.txt"
                c.put(path, json={"if_version": 0, "content": "private-" + k}).raise_for_status()
                read = {"path": path, "version": 1}
                assignment = {
                    "plan_id": plan,
                    "id": k,
                    "digest": rev["digest"],
                    "criterion": t["success"],
                    "branch_files": [],
                }
                submit = {"prompt": t["goal"], "task": assignment, "required_reads": [read]}
                headers = {"Idempotency-Key": k, **auth(lead if k == "join" else reader)}
                assert (
                    c.post(route, json=submit, headers={**headers, **auth(reviewer)}).status_code
                    == 403
                )
                # A replacement credential cannot take an earlier reviewer's place.
                replacement = person(lead.tenant, approve=True)
                rotated = create_app(
                    store, [lead, reader, replacement], gateway, mode="agent", embedded_worker=False
                )
                with TestClient(rotated) as new_client:
                    assert new_client.post(route, json=submit, headers=headers).status_code == 403
                if k == "join" and changed in ("before", "other"):
                    source = "source" if changed == "before" else "parallel"
                    c.put(
                        f"/memories/{source}.txt", json={"if_version": 1, "content": "corrected"}
                    ).raise_for_status()
                    if changed == "before":
                        response = c.post(route, json=submit, headers=headers)
                        assert (
                            response.status_code == 409
                            and response.json()["detail"] == "memory_changed"
                        )
                        return
                if changed == "retry" and k == "parallel":
                    limited = {**submit, "limits": {"tokens": 1}}
                    original = (
                        c.post(route, json=limited, headers=headers).raise_for_status().json()
                    )
                    count = len(fake.requests)
                    assert Worker(store, gateway, "agent").once()
                    assert len(fake.requests) == count
                    failed = c.get("/runs/" + original["id"]).json()
                    assert failed["error"] == "token_limit"
                    assert c.post(route, json=limited, headers=headers).json() == original
                    headers = {**headers, "Idempotency-Key": "again"}
                    assert c.post(route, json=submit, headers=headers).status_code == 409
                    replacement = {**assignment, "id": "again", "retry_of": original["id"]}
                    submit = {**submit, "task": replacement}
                    for wrong in (
                        {"task": {**replacement, "id": "source"}},
                        {"task": {**replacement, "retry_of": completed["source"]}},
                        {"task": {**replacement, "branch_files": None}},
                        {"required_reads": [{"path": "/memories/source.txt", "version": 1}]},
                    ):
                        assert (
                            c.post(route, json={**submit, **wrong}, headers=headers).status_code
                            == 409
                        )
                    assert (
                        c.post(
                            route, json=submit, headers={**headers, **auth(reviewer)}
                        ).status_code
                        == 403
                    )
                rid = c.post(route, json=submit, headers=headers).raise_for_status().json()["id"]
                completed[k] = rid
                if changed == "retry" and k == "parallel":
                    new = c.post(route, json=submit, headers=headers).raise_for_status().json()
                    assert new["id"] == rid != original["id"]
                    assert c.get(f"/runs/{rid}").json()["session_id"] != failed["session_id"]
                    item = c.get(root + "/tasks").json()["tasks"][k]
                    assert item["assignment_id"] == "again"
                    assert item["failed_attempts"] == [
                        {"id": k, "run_id": original["id"], "error": "token_limit"}
                    ]
                if changed == "retry" and k == "join":
                    queued = store.events((lead.tenant, lead.user), rid)[0]["data"]
                    assert queued["prerequisites"]["source"]["run_id"] == completed["source"]
                    assert queued["prerequisites"]["parallel"]["run_id"] == completed["parallel"]
                if k == "join" and changed == "after":
                    c.put(
                        "/memories/source.txt", json={"if_version": 1, "content": "corrected"}
                    ).raise_for_status()
                    before = len(fake.requests)
                    assert Worker(store, gateway, "agent").once()
                    assert len(fake.requests) == before
                    assert c.get(f"/runs/{rid}").json()["error"] == "memory_changed"
                    return
                fake.replies.extend(
                    [tool_call(json.dumps(read), usage=USAGE), text("raw-" + k, usage=USAGE)]
                )
                assert Worker(store, gateway, "agent").once()
                msg = json.dumps(fake.requests[-1]["messages"])
                assert (
                    "Unrelated proposal" not in msg and "Original planning instruction" not in msg
                )
                assert ("reviewed-source" in msg) == (k == "join")
                assert all(
                    s not in msg
                    for s in [
                        "private-source",
                        "private-parallel",
                        "raw-source",
                        "raw-parallel",
                        "reviewed-parallel",
                    ]
                )
                a = c.get(f"/runs/{rid}").json()["approval"]
                c.post(
                    "/approvals/" + a["id"] + "/decision",
                    json={"digest": a["digest"], "approve": True},
                ).raise_for_status()
                assert Worker(store, gateway, "agent").once()
                item = c.get(root + "/tasks").json()["tasks"][k]
                result = {"digest": item["result_digest"], "accept": True}
                review = f"/runs/{rid}/review"
                assert c.post(review, json=result, headers=auth(reviewer)).status_code == 422
                result.update(summary="reviewed-" + k)
                assert c.post(review, json=result, headers=headers).status_code == 403
                assert (
                    c.post(
                        review,
                        json={**result, "summary": "password=example"},
                        headers=auth(reviewer),
                    ).status_code
                    == 422
                )
                for _ in range(2):
                    assert c.post(review, json=result, headers=auth(reviewer)).status_code == 204
                assert (
                    c.post(
                        review, json={**result, "summary": "replacement"}, headers=auth(reviewer)
                    ).status_code
                    == 409
                )
            assert all(
                t["status"] == "accepted" for t in c.get(root + "/tasks").json()["tasks"].values()
            )
