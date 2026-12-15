"""Inspect the OTLP bytes at a local HTTP collector, including delayed delivery."""

import os
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg
import pytest
from fake_inference import FakeInference, text, tool_call
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from test_authorization import ANSWER, DOC, NOTE, OWNER, decide, instance, rules, submit  # noqa: F401
from test_workspace import KEY, db, proposal, setup_run  # noqa: F401

from polyagent_runtime import telemetry
from polyagent_runtime.executor import Executor
from polyagent_runtime.gateway import Gateway
from polyagent_runtime.runner import Worker


@pytest.fixture
def collector(monkeypatch):
    class Sink(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.server.received.append(
                (self.path, self.rfile.read(int(self.headers["content-length"])))
            )
            self.send_response(self.server.status)
            self.send_header("Location", "/other")
            self.end_headers()
            if self.server.partial:
                reply = ExportTraceServiceResponse()
                reply.partial_success.rejected_spans = 1
                reply.partial_success.error_message = "sensitive collector message"
                self.wfile.write(reply.SerializeToString())

    with ThreadingHTTPServer(("127.0.0.1", 0), Sink) as server:
        server.endpoint = f"http://127.0.0.1:{server.server_port}/v1/traces"
        server.received = []
        server.status = 200
        server.partial = False
        monkeypatch.setenv("RUNTIME_TRACE", "otlp")
        monkeypatch.setenv("RUNTIME_OTLP_ENDPOINT", server.endpoint)
        monkeypatch.setenv("OTEL_BSP_SCHEDULE_DELAY", "600000")
        monkeypatch.setattr(telemetry, "_tracer", telemetry._tracer)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            yield server
        finally:
            server.shutdown()
            t.join()


@contextmanager
def sending(store):
    provider = telemetry.configure_tracing(store)
    try:
        yield provider
    finally:
        provider.shutdown()


def spans(collector):
    for path, body in collector.received:
        assert path == "/v1/traces"
        for resource in ExportTraceServiceRequest.FromString(body).resource_spans:
            for scope in resource.scope_spans:
                yield from scope.spans


def test_mixed_clearance_and_queued_policy_change(instance, collector, caplog):  # noqa: F811
    store, fake, worker = instance
    policy = rules(fake.url)
    policy.collector = collector.endpoint
    policy.classes["default"].delivery = ["trace"]
    policy.classes["internal"].targets = ["local"]
    store.install_policy(policy, 0)
    with sending(store) as provider:
        # Spans already in the queue at the first turn inherit the new restriction.
        hidden = submit(store, "private prompt")
        assert worker.once()
        decide(store, hidden)
        assert worker.once()
        assert store.get_run(OWNER, hidden)["status"] == "succeeded"
        fake.replies[:] = [text("visible answer", usage={"total_tokens": 5})]
        allowed = submit(store, "visible prompt", key="visible")
        assert worker.once()
        assert not collector.received
        assert provider.force_flush()
        saved = list(spans(collector))
        assert {s.name for s in saved} == {"invoke_agent", "chat"}
        assert len({s.trace_id for s in saved}) == 1
        for s in saved:
            assert {a.key: a.value.string_value for a in s.attributes}["runtime.run_id"] == allowed
        assert len(collector.received) == 1
        body = collector.received[0][1]
        for word in (NOTE, DOC, "visible prompt", "visible answer", hidden, "private prompt"):
            assert word.encode() not in body
        assert "trace_denied spans=" in caplog.text
        fake.replies[:] = [ANSWER]
        submit(store, "wait", key="queue")
        assert worker.once()
        policy.subjects.pop(0)
        store.install_policy(policy, 1)
        assert provider.force_flush()
        assert len(collector.received) == 1
        store.install_policy(rules(fake.url), 2)
        fake.replies[:] = [ANSWER]
        submit(store, "no collector", key="disabled")
        assert worker.once()
    assert len(collector.received) == 1


def test_untrusted_fields_and_recipient_failure(instance, collector, caplog):  # noqa: F811
    store, fake, worker = instance
    policy = rules(fake.url)
    policy.collector = collector.endpoint
    for cls in policy.classes.values():
        cls.delivery = ["trace"]
    store.install_policy(policy, 0)
    with sending(store) as provider:
        run = submit(store, "not in any span")
        assert worker.once()
        decide(store, run)
        assert worker.once()
        session = store.get_run(OWNER, run)["session_id"]
        with telemetry.span(
            "invoke_agent",
            **{
                "runtime.run_id": run,
                "gen_ai.conversation.id": session,
                "runtime.policy_version": 1,
            },
        ) as current:
            current.set_attribute("runtime.error", "secret message")
            current.add_event("private event")
        assert provider.force_flush()
        assert "trace_invalid_metadata" in caplog.text
        assert {s.name for s in spans(collector)} == {"invoke_agent", "chat", "execute_tool"}
        for _, payload in collector.received:
            for word in (NOTE, DOC, "not in any span", "secret message", "private event"):
                assert word.encode() not in payload
        for failure in (307, 503, 200, 200):
            collector.partial = failure == 200 and not collector.partial
            collector.status = failure
            before = len(collector.received)
            fake.replies[:] = [ANSWER]
            submit(store, key=str(failure) + str(collector.partial))
            assert worker.once()
            assert provider.force_flush()
            assert len(collector.received) == before + 1
        assert caplog.text.count("trace_delivery_failed") == 3
        assert "sensitive collector message" not in caplog.text
        before = len(collector.received)
        policy.collector = collector.endpoint + "/other"
        store.install_policy(policy, 1)
        fake.replies[:] = [ANSWER]
        submit(store, key="different")
        assert worker.once()
    assert len(collector.received) == before


def test_corrections_count_once_each_and_denials_never_contact_model(instance, collector):  # noqa: F811
    store, fake, worker = instance
    policy = rules(fake.url)
    policy.collector = collector.endpoint
    for cls in policy.classes.values():
        cls.delivery = ["trace"]
    store.install_policy(policy, 0)
    fake.replies[:] = [
        tool_call('{"unexpected":"invalid sample"}', usage={"total_tokens": 7}),
        ANSWER,
    ]
    with sending(store):
        run = submit(store, key="retry")
        assert worker.once()
        assert store.get_run(OWNER, run)["status"] == "succeeded"
        denied = submit(store, "SENSITIVE", key="deny")
        assert worker.once()
        assert store.get_run(OWNER, denied)["error"] == "policy_destination"
    chats = [s for s in spans(collector) if s.name == "chat"]
    assert len(chats) == len(fake.requests) == 2
    assert all(b"invalid sample" not in body for _, body in collector.received)
    refs = [{a.key: a.value for a in s.attributes} for s in chats]
    assert all(r["runtime.run_id"].string_value == run for r in refs)
    assert [r["runtime.total_tokens"].int_value for r in refs] == [7, 12]
    assert [r["runtime.attempts"].int_value for r in refs] == [1, 2]
    assert all(r["runtime.generation"].int_value == 1 for r in refs)


def test_background_receipt_is_not_a_new_execution(db, collector, monkeypatch):  # noqa: F811
    if not os.getenv("RUNTIME_TEST_KVM_IMAGE"):
        pytest.skip("Requires KVM")
    store, owner, session = db
    run, generation = setup_run(db, {"test.py": "print(291)"})
    call = proposal("run_command", {"argv": ["python", "test.py"]})
    store.request_approval(run, generation, call, 60)
    approval = store.get_run(owner, run)["approval"]
    store.decide(owner, approval["id"], approval["digest"], True, "op", background=True)
    executor = Executor(store.workspace_image, int(os.environ["RUNTIME_TEST_KVM_GID"]))

    def interrupt(*_):
        raise psycopg.OperationalError("lost response after guest release")

    with sending(store), FakeInference(KEY, replies=[text("done")]) as fake:
        first = Worker(store, None, "agent", executor=executor, background=True)
        with monkeypatch.context() as patch:
            patch.setattr(store, "return_command", interrupt)
            with pytest.raises(psycopg.OperationalError):
                first.once()
        with store._transaction("worker", owner) as conn:
            conn.execute("UPDATE runs SET lease_until=clock_timestamp() WHERE id=%s", (run,))
        assert Worker(store, None, "agent", executor=executor, background=True).once()
        assert Worker(
            store, Gateway(fake.url, "local-agent", KEY), "agent", executor=executor
        ).once()
        assert len(fake.requests) == 1
    assert store.get_run(owner, run)["result"] == "done"
    events = store.events(owner, run)
    [started] = [e for e in events if e["kind"] == "tool.started"]
    [completed] = [e for e in events if e["kind"] == "tool.completed"]
    assert completed["data"]["result"]["command"]["stdout"] == "291\n"
    saved = list(spans(collector))
    assert len([s for s in saved if s.name == "invoke_agent"]) == 3
    [tool] = [s for s in saved if s.name == "execute_tool"]
    attrs = {a.key: a.value for a in tool.attributes}
    assert attrs["runtime.run_id"].string_value == run
    assert attrs["gen_ai.conversation.id"].string_value == session
    assert attrs["runtime.policy_version"].int_value == 0
    assert attrs["runtime.generation"].int_value == started["generation"] == completed["generation"]
    assert attrs["gen_ai.tool.call.id"].string_value == call["id"] == completed["data"]["call_id"]
    assert (
        attrs["runtime.approval_id"].string_value
        == approval["id"]
        == completed["data"]["approval_id"]
    )
    assert all(b"test.py" not in body for _, body in collector.received)
