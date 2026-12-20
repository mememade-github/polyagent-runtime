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
from test_alternate import overloaded, pair  # noqa: F401
from test_authorization import ANSWER, DOC, NOTE, OWNER, decide, decisions, instance, rules, submit  # noqa: F401
from test_mcp import completed, connected, due, peer, queue_task  # noqa: F401
from test_storage import Assignment, _draft
from test_workspace import KEY, db, proposal, setup_run  # noqa: F401

from polyagent_runtime import authorization, telemetry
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
                assert scope.schema_url == "https://opentelemetry.io/schemas/1.40.0"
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
                "runtime.generation": 1,
                "runtime.claim_seq": 2,
                "gen_ai.provider.name": "polyagent_runtime",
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
    claims = {
        e["generation"]: e["seq"]
        for e in events
        if e["kind"] == "run.claimed" and e["data"].get("background")
    }
    assert len(claims) == 2
    assert attrs["runtime.claim_seq"].int_value == claims[started["generation"]]
    assert "runtime.plan_id" not in attrs
    print("two supervisor claims, tool span tied to first claim", claims[started["generation"]])
    assert attrs["gen_ai.tool.call.id"].string_value == call["id"] == completed["data"]["call_id"]
    assert (
        attrs["runtime.approval_id"].string_value
        == approval["id"]
        == completed["data"]["approval_id"]
    )
    assert all(b"test.py" not in body for _, body in collector.received)


@pytest.mark.parametrize("connected", [True], indirect=True)
def test_trace_counts_execution_separately_from_task_polls(connected, collector):  # noqa: F811
    store, fake, worker, remote = connected
    with store._transaction("worker") as conn:
        version, policy = authorization.current(conn)
    policy.collector = collector.endpoint
    policy.classes["default"].delivery = ["trace"]
    store.install_policy(policy, version)
    with sending(store):
        rid = queue_task(connected)
        remote.updates = [{"status": "working"}, completed()]
        for _ in range(2):
            due(store, rid)
            assert worker.once()
    history = store.events(OWNER, rid)
    [receipt] = [e for e in history if e["kind"] == "tool.completed"]
    saved = list(spans(collector))
    calls = [s for s in saved if s.name == "execute_tool"]
    polls = [s for s in saved if s.name == "mcp.tasks.get"]
    print(
        "MCP received",
        len(remote.writes),
        "calls",
        len(remote.polls),
        "polls. Collector",
        len(calls),
        "calls",
        len(polls),
        "polls.",
    )
    assert len(calls) == 1
    assert len(remote.writes) == 1
    assert len(polls) == len(remote.polls) == 2
    assert len([s for s in saved if s.name == "chat"]) == len(fake.requests) == 2
    for item in calls + polls:
        attrs = {a.key: a.value.string_value for a in item.attributes}
        assert attrs["gen_ai.tool.call.id"] == receipt["data"]["call_id"]
        assert attrs["runtime.approval_id"] == receipt["data"]["approval_id"]
    assert all(s.status.code == 0 for s in saved)
    for _, body in collector.received:
        assert (
            remote.secret.encode() not in body and b"server-id" not in body and b"teal" not in body
        )


def test_governed_model_and_denied_claim_reconcile_with_ledger(instance, collector):  # noqa: F811
    store, fake, worker = instance
    policy = rules(fake.url)
    policy.collector = collector.endpoint
    for cls in policy.classes.values():
        cls.delivery = ["trace"]
    store.install_policy(policy, 0)
    fake.replies = [
        text(
            "output specimen",
            usage={
                "total_tokens": 17,
                "prompt_tokens": 12,
                "completion_tokens": 5,
                "prompt_tokens_details": {"cached_tokens": 4},
            },
        ),
        (500, {"error": {"message": "model private failure"}}),
    ]
    with sending(store):
        success = submit(store, "input specimen")
        assert worker.once()
        failed = submit(store, key="error")
        assert worker.once()
        denied = submit(store, "SENSITIVE", key="deny")
        assert worker.once()
    assert store.get_run(OWNER, success)["status"] == "succeeded"
    assert store.get_run(OWNER, failed)["status"] == "failed"
    assert store.get_run(OWNER, denied)["error"] == "policy_destination"
    assert len(fake.requests) == 2
    records = list(spans(collector))
    assert len(records) == 5
    for rid in [success, failed, denied]:
        history = store.events(OWNER, rid)
        [claim] = [e for e in history if e["kind"] == "run.claimed"]
        group = [
            s
            for s in records
            if any(a.key == "runtime.run_id" and a.value.string_value == rid for a in s.attributes)
        ]
        [root] = [s for s in group if s.name == "invoke_agent"]
        assert root.kind == root.SPAN_KIND_INTERNAL
        assert root.status.code == (0 if rid == success else 2)
        for item in group:
            attrs = {a.key: a.value for a in item.attributes}
            assert attrs["runtime.generation"].int_value == claim["generation"]
            assert attrs["runtime.claim_seq"].int_value == claim["seq"]
            assert attrs["gen_ai.operation.name"].string_value == item.name
            if item.status.code == 2:
                assert attrs["error.type"].string_value in {"GatewayError", "StorageError"}
                assert not item.status.message
        attempts = store.get_run(OWNER, rid)["model_attempts"]
        chats = [s for s in group if s.name == "chat"]
        print(
            "ledger and OTLP",
            "success" if rid == success else "failed" if rid == failed else "denied",
            claim["seq"],
            len(attempts),
            len(chats),
        )
        assert len(chats) == len(attempts) == int(rid != denied)
        if rid == denied:
            continue
        [model] = chats
        assert model.kind == model.SPAN_KIND_CLIENT and model.parent_span_id == root.span_id
        assert model.status.code == root.status.code
        a = {f.key: f.value for f in model.attributes}
        assert a["runtime.attempts"].int_value == attempts[0]["attempt"]
        [decision] = [e for e in history if e["seq"] == attempts[0]["policy_seq"]]
        assert decision["kind"] == "policy.model"
        assert a["gen_ai.provider.name"].string_value == "litellm"
        assert (
            a["gen_ai.request.model"].string_value
            == decision["data"]["deployment"]
            == fake.requests[0]["model"]
        )
        if rid == success:
            for key, n in [
                ("input_tokens", 12),
                ("output_tokens", 5),
                ("cache_read.input_tokens", 4),
            ]:
                assert a["gen_ai.usage." + key].int_value == n
        else:
            assert a["runtime.usage_partial"].bool_value
            assert "gen_ai.usage.input_tokens" not in a
    for _, body in collector.received:
        for word in (
            "model private failure",
            "input specimen",
            "output specimen",
            "SENSITIVE",
            "http://inference",
            "local-agent",
        ):
            assert word.encode() not in body


def test_plan_reference_across_approval(instance, collector):  # noqa: F811
    store, fake, worker = instance
    sid = store.create_session(OWNER)
    plan = _draft(store, OWNER, sid)
    run = store.enqueue(
        OWNER,
        sid,
        "task",
        "inspect",
        "agent",
        recipient="sender",
        task=Assignment(**plan, id="first", criterion="Check note"),
        required_reads=[{"path": DOC, "version": 1}],
    )
    with sending(store):
        assert worker.once()
        decide(store, run)
        assert worker.once()
    history = store.events(OWNER, run)
    claims = {e["generation"]: e["seq"] for e in history if e["kind"] == "run.claimed"}
    assert len(claims) == 2 and history[-1]["kind"] == "run.succeeded"
    saved = list(spans(collector))
    assert len(saved) == 5 and len(fake.requests) == 2
    for record in saved:
        tags = {a.key: a.value for a in record.attributes}
        assert tags["runtime.plan_id"].string_value == plan["plan_id"]
        assert tags["runtime.run_id"].string_value == run
        assert claims[tags["runtime.generation"].int_value] == tags["runtime.claim_seq"].int_value
        if record.name == "chat":
            assert tags["gen_ai.provider.name"].string_value == "openai_compatible"
            assert "gen_ai.request.model" not in tags
    print("task across approval and two claims", claims, len(saved), "spans match the plan and run")


def test_auto_zero_temperature_reconciles_wire_policy_and_trace(instance, collector):  # noqa: F811
    store, fake, worker = instance
    policy = rules(fake.url)
    policy.collector = collector.endpoint
    policy.classes["internal"].targets = ["local"]
    for cls in policy.classes.values():
        cls.delivery = ["trace"]
    store.install_policy(policy, 0)
    worker.gateway = Gateway(fake.url, fake.model, "key", auto_zero_deployment="e" * 64)
    fake.replies = [
        tool_call(f'{{"path":"{DOC}","version":1}}', usage={"total_tokens": 17}),
        ANSWER,
        ANSWER,
    ]

    def chat_by_attempt(run_id):
        found = {}
        for s in spans(collector):
            if s.name != "chat":
                continue
            attrs = {a.key: a.value for a in s.attributes}
            if attrs["runtime.run_id"].string_value == run_id:
                attempt = attrs["runtime.attempts"].int_value
                assert attempt not in found
                found[attempt] = attrs
        return found

    with sending(store) as provider:
        matched = submit(store, "read note", key="matched")
        assert worker.once()
        decide(store, matched)
        assert worker.once()
        assert provider.force_flush()
        # Flush before policy rotation so matched's spans are delivered under policy v1.
        flushed = chat_by_attempt(matched)
        assert set(flushed) == {1, 2}
        assert flushed[1]["runtime.generation"].int_value == 1
        assert flushed[1]["runtime.policy_version"].int_value == 1
        assert flushed[1]["gen_ai.request.model"].string_value == "e" * 64
        flushed_temp = flushed[1]["gen_ai.request.temperature"]
        assert flushed_temp.WhichOneof("value") == "double_value"
        assert flushed_temp.double_value == 0.0
        assert flushed[2]["runtime.generation"].int_value == 2
        assert flushed[2]["runtime.policy_version"].int_value == 1
        assert flushed[2]["gen_ai.request.model"].string_value == "e" * 64
        assert "gen_ai.request.temperature" not in flushed[2]

        denied = submit(store, "SENSITIVE", key="denied-auto")
        # Remove internal target so SENSITIVE is denied before sending.
        policy.classes["internal"].targets = []
        store.install_policy(policy, 1)
        assert worker.once()
        assert len(fake.requests) == 2
        worker.gateway = Gateway(fake.url, fake.model, "key", auto_zero_deployment="9" * 64)
        stale = submit(store, "plain", key="stale")
        assert worker.once()

    assert store.get_run(OWNER, matched)["status"] == "succeeded"
    assert store.get_run(OWNER, denied)["error"] == "policy_destination"
    assert store.get_run(OWNER, stale)["status"] == "succeeded"

    # Wire payloads: proposal (auto, matched) has 0.0; follow-up (none) and stale omit it.
    assert len(fake.requests) == 3
    assert fake.requests[0]["temperature"] == 0.0
    assert "temperature" not in fake.requests[1]
    assert "temperature" not in fake.requests[2]

    # Ledger policy.model events match wire payloads exactly.
    matched_decisions = [
        e["data"] for e in store.events(OWNER, matched) if e["kind"] == "policy.model"
    ]
    assert matched_decisions[0]["temperature"] == 0.0
    assert "temperature" not in matched_decisions[1]
    denied_decisions = [
        e["data"] for e in store.events(OWNER, denied) if e["kind"] == "policy.model"
    ]
    assert denied_decisions[0]["decision"] == "policy_destination"
    assert "temperature" not in denied_decisions[0]
    stale_decisions = [e["data"] for e in store.events(OWNER, stale) if e["kind"] == "policy.model"]
    assert "temperature" not in stale_decisions[0]

    # OTLP chat spans reconcile with policy.model and wire payloads by run and attempt sequence.
    chats = [s for s in spans(collector) if s.name == "chat"]
    assert len(chats) == 3
    matched_spans = chat_by_attempt(matched)
    stale_spans = chat_by_attempt(stale)
    assert set(matched_spans) == {1, 2}
    assert set(stale_spans) == {1}
    assert not chat_by_attempt(denied)
    assert matched_spans[1]["runtime.generation"].int_value == 1
    assert matched_spans[1]["runtime.policy_version"].int_value == 1
    assert matched_spans[1]["gen_ai.request.model"].string_value == "e" * 64
    matched_temp = matched_spans[1]["gen_ai.request.temperature"]
    assert matched_temp.WhichOneof("value") == "double_value"
    assert matched_temp.double_value == 0.0
    assert matched_spans[2]["runtime.generation"].int_value == 2
    assert matched_spans[2]["runtime.policy_version"].int_value == 1
    assert matched_spans[2]["gen_ai.request.model"].string_value == "e" * 64
    assert "gen_ai.request.temperature" not in matched_spans[2]
    assert stale_spans[1]["runtime.generation"].int_value == 1
    assert stale_spans[1]["runtime.policy_version"].int_value == 2
    assert stale_spans[1]["gen_ai.request.model"].string_value == "e" * 64
    assert "gen_ai.request.temperature" not in stale_spans[1]


def test_alternate_overload_omits_temperature_across_wire_ledger_and_trace(
    pair,  # noqa: F811
    collector,
):
    from polyagent_runtime.storage import Limits

    store, a, b, worker, policy = pair
    policy.collector = collector.endpoint
    for cls in policy.classes.values():
        cls.delivery = ["trace"]
    store.install_policy(policy, 0)
    opted_in_alternate = Gateway(b.url, a.model, "other", auto_zero_deployment="f" * 64)
    worker.gateway = Gateway(
        a.url,
        a.model,
        "key",
        alternate=opted_in_alternate,
        auto_zero_deployment="e" * 64,
    )
    a.replies[:] = [overloaded(429)]
    b.replies[:] = [text("ALT-OK")]

    with sending(store) as provider:
        rid = store.enqueue(
            OWNER,
            None,
            "alt-temp",
            "hello",
            "agent",
            recipient="sender",
            allow_questions=True,
            limits=Limits(requests=4),
        )
        assert worker.once()
        assert provider.force_flush()

    assert store.get_run(OWNER, rid)["status"] == "succeeded"
    assert len(a.requests) == 1 and len(b.requests) == 1
    assert a.requests[0]["temperature"] == 0.0
    assert "temperature" not in b.requests[0]

    primary_decision, alt_decision = decisions(store, rid)
    assert primary_decision["temperature"] == 0.0 and "alternate_for" not in primary_decision
    assert "temperature" not in alt_decision and alt_decision["alternate_for"] == 1

    chats = {}
    for s in spans(collector):
        if s.name != "chat":
            continue
        attrs = {a.key: a.value for a in s.attributes}
        assert attrs["runtime.run_id"].string_value == rid
        attempt = attrs["runtime.attempts"].int_value
        assert attempt not in chats
        chats[attempt] = attrs
    assert set(chats) == {1, 2}
    assert chats[1]["gen_ai.request.model"].string_value == "e" * 64
    primary_temp = chats[1]["gen_ai.request.temperature"]
    assert primary_temp.WhichOneof("value") == "double_value"
    assert primary_temp.double_value == 0.0
    assert chats[2]["gen_ai.request.model"].string_value == "f" * 64
    assert "gen_ai.request.temperature" not in chats[2]
