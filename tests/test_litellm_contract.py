"""The real LiteLLM proxy between the runtime and an unkeyed inference service.

Opt-in with RUNTIME_LITELLM_TEST=1. Starts `litellm[proxy]==1.113.3` with uvx, as
REFERENCE describes it, in a clean environment on loopback, in front of the fake.
"""

import json
import os
import signal
import socket
import subprocess
from contextlib import contextmanager
from pathlib import Path
from secrets import token_hex
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest
from fake_inference import (
    PARALLEL_REASON,
    PARALLEL_REJECTED,
    STRICT_REASON,
    STRICT_REJECTED,
    FakeInference,
    chunk,
    sse,
    text,
    tool_call,
)

from polyagent_runtime.gateway import Gateway, GatewayError, TokenDetail
from polyagent_runtime.harness import TOOL
from polyagent_runtime.runner import Worker
from polyagent_runtime.storage import Store

pytestmark = pytest.mark.skipif(
    os.getenv("RUNTIME_LITELLM_TEST") != "1", reason="Set RUNTIME_LITELLM_TEST=1"
)

CONFIG = Path(__file__).parents[1] / "deploy" / "litellm.yaml"
ALIAS = "local-model"
SERVED = "example-chat"
MASTER = "sk-" + token_hex(32)
PLACEHOLDER = "unused-placeholder"
DOC = "Meeting at 10:30."
ARGS = '{"path": "/memories/note.txt", "version": 1}'
USAGE = {"prompt_tokens": 30, "completion_tokens": 5, "total_tokens": 35}
MESSAGES = [{"role": "system", "content": "Answer."}, {"role": "user", "content": "My note?"}]
GUARD = """model_list:
  - model_name: vllm
    litellm_params:
      model: hosted_vllm/example-chat
      api_base: os.environ/INFERENCE_BASE_URL
      num_retries: 0
  - model_name: prefixed
    litellm_params:
      custom_llm_provider: openai
      model: hosted_vllm/example-chat
      api_base: os.environ/INFERENCE_BASE_URL
      api_key: os.environ/INFERENCE_API_KEY
      num_retries: 0
  - model_name: keyless
    litellm_params:
      model: openai/example-chat
      api_base: os.environ/INFERENCE_BASE_URL
      num_retries: 0
general_settings:
  master_key: os.environ/LITELLM_MASTER_KEY
litellm_settings:
  drop_params: false
  num_retries: 0
  turn_off_message_logging: true
"""


def served(stream, error=None):
    """The inference service's shape: an envelope on every chunk, then its report chunk
    and [DONE], or an error event without [DONE]."""
    envelope = {"id": "chatcmpl-up", "object": "chat.completion.chunk", "created": 1}
    envelope["model"] = SERVED
    events = [e for e in stream.split("\n\n") if e.startswith("data: {")]
    chunks = [{**envelope, **json.loads(e[6:])} for e in events]
    if error:
        return sse(*chunks, {"error": error}, done=False)
    chunks.append({**envelope, "choices": [], "polyagent": {"profile": SERVED, "checks": []}})
    return sse(*chunks)


@contextmanager
def proxy(config, upstream):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # No inherited variables, so no credentials, database or proxy settings.
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ["HOME"],
        "INFERENCE_BASE_URL": upstream,
        "INFERENCE_MODEL": SERVED,
        "INFERENCE_API_KEY": PLACEHOLDER,
        "LITELLM_MASTER_KEY": MASTER,
        "LITELLM_OFFLINE_MODE": "true",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        "DO_NOT_TRACK": "1",
        "LITELLM_TELEMETRY": "false",
    }
    command = ["uvx", "--from", "litellm[proxy]==1.113.3", "litellm", "--config", str(config)]
    process = subprocess.Popen(
        [*command, "--host", "127.0.0.1", "--port", str(port)],
        env=env,
        cwd=Path(config).parent,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = monotonic() + 180
        while True:
            assert process.poll() is None, "the proxy exited"
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health/liveliness").status_code == 200:
                    break
            except httpx.TransportError:
                pass
            assert monotonic() < deadline, "the proxy did not start"
            sleep(0.2)
        yield f"http://127.0.0.1:{port}/v1"
    finally:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


@pytest.fixture(scope="module")
def fake():
    with FakeInference(None, SERVED) as upstream:
        yield upstream


@pytest.fixture(scope="module")
def litellm(fake):
    with proxy(CONFIG, fake.url) as url:
        yield url


@pytest.fixture(scope="module")
def guard(fake, tmp_path_factory):
    config = tmp_path_factory.mktemp("litellm") / "guard.yaml"
    config.write_text(GUARD)
    with proxy(config, fake.url) as url:
        yield url


@pytest.fixture
def store():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to an isolated PostgreSQL database")
    db = Store(url)
    db.migrate()
    return db


class Recorder(httpx.HTTPTransport):
    """What the runtime sent and what the proxy returned, byte for byte."""

    def __init__(self):
        super().__init__()
        self.sent, self.received = [], []

    def handle_request(self, request):
        if request.method == "POST":
            self.sent.append(json.loads(request.content))
        response = super().handle_request(request)
        body = response.read()
        self.received.append((response.status_code, body.decode()))
        headers = {"content-type": response.headers.get("content-type", "")}
        return httpx.Response(response.status_code, headers=headers, content=body)


def exchange(fake, litellm, replies, messages=MESSAGES, alias=ALIAS, **options):
    """Send one completion through the proxy. Return the runtime's request, what the
    inference service received, the proxy's reply and the runtime's outcome."""
    fake.replies[:] = replies
    seen = len(fake.requests)
    recorder = Recorder()
    gateway = Gateway(litellm, alias, MASTER, transport=recorder)
    try:
        outcome = gateway.complete(messages, max_tokens=1024, **options)
    except GatewayError as exc:
        outcome = exc
    (sent,) = recorder.sent
    (reply,) = recorder.received
    return sent, fake.requests[seen:], reply, outcome


def data(stream):
    return [json.loads(e[6:]) for e in stream.split("\n\n") if e.startswith("data: {")]


def test_g_readiness_needs_the_proxy_key(fake, litellm):
    Gateway(litellm, ALIAS, MASTER).check()
    assert httpx.get(litellm + "/models").status_code == 401
    with pytest.raises(GatewayError, match="gateway_unauthenticated"):
        Gateway(fake.url, SERVED, MASTER).check()


def test_a_c_d_tool_request_and_rechunked_call(fake, litellm):
    replies = [served(tool_call(ARGS, usage=USAGE, pieces=3))]
    sent, (upstream,), (status, stream), outcome = exchange(
        fake, litellm, replies, tools=[TOOL], tool_choice="auto"
    )
    # (a) Everything the runtime sent arrives unchanged except the resolved model name.
    assert upstream == {**sent, "model": SERVED}
    assert upstream["tools"] == [TOOL]
    function = upstream["tools"][0]["function"]
    assert function["strict"] is True and function["parameters"]["additionalProperties"] is False
    assert upstream["tool_choice"] == "auto" and upstream["parallel_tool_calls"] is False
    assert fake.auth[-1] == "Bearer " + PLACEHOLDER
    # (c) The proxy keeps finish_reason, sends id and name once and repeats the type.
    chunks = data(stream)
    assert status == 200 and all(c["model"] == ALIAS for c in chunks)
    parts = [c["choices"][0]["delta"].get("tool_calls") for c in chunks if c["choices"]]
    first, *later = [p[0] for p in parts if p]
    assert first["id"] == "call-1" and first["function"]["name"] == "read_document"
    assert len(later) == 3
    assert all(p.keys() == {"index", "type", "function"} for p in later)
    assert all(p["type"] == "function" and p["function"].keys() == {"arguments"} for p in later)
    finishes = [c["choices"][0]["finish_reason"] for c in chunks if c["choices"]]
    assert finishes[-1] == "tool_calls" and not any(finishes[:-1])
    # (d) The report loses its polyagent field and the usage chunk follows it.
    assert [c.keys() for c in chunks[-2:]] == [
        {"id", "created", "model", "object", "choices"},
        {"id", "created", "model", "object", "choices", "usage"},
    ]
    assert outcome[:5] == (
        "",
        {"id": "call-1", "name": "read_document", "arguments": ARGS},
        35,
        "tool_calls",
        TokenDetail(30, 5),
    )


@pytest.mark.parametrize("tool", [True, False])
def test_buffered_reply_needs_a_separate_finish(fake, litellm, tool):
    """A complete upstream result can still be reordered by the pinned proxy."""
    delta = {"role": "assistant", "content": "" if tool else "blue"}
    options = {}
    if tool:
        delta["tool_calls"] = [
            {
                "index": 0,
                "id": "c1",
                "type": "function",
                "function": {"name": "read_document", "arguments": ARGS},
            }
        ]
        options = {"tools": [TOOL], "tool_choice": "auto"}
    finish = "tool_calls" if tool else "stop"
    for separate in (False, True):
        frames = [chunk(delta), chunk(finish=finish)] if separate else [chunk(delta, finish)]
        frames.append({"choices": [], "usage": USAGE})
        sent, (upstream,), (status, stream), outcome = exchange(
            fake, litellm, [served(sse(*frames))], **options
        )
        assert upstream == {**sent, "model": SERVED} and status == 200
        first, second, third, usage = data(stream)
        assert first["choices"][0]["finish_reason"] is None
        assert usage["usage"]["total_tokens"] == 35
        end, report = (second, third) if separate else (third, second)
        assert end["choices"][0]["finish_reason"] == finish
        assert report["choices"] == [] and "usage" not in report
        if not separate:
            assert isinstance(outcome, GatewayError) and str(outcome) == "invalid_stream"
            assert outcome.usage is None
            continue
        assert outcome.usage_total == 35 and outcome.finish_reason == finish
        if tool:
            assert outcome.call == {"id": "c1", "name": "read_document", "arguments": ARGS}
        else:
            assert outcome.text == "blue" and outcome.call is None


def test_b_follow_up_messages_arrive_with_their_exact_keys(fake, litellm):
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "read_document", "arguments": ARGS},
    }
    history = [
        *MESSAGES,
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {"role": "tool", "tool_call_id": "c1", "content": DOC},
    ]
    replies = [served(text("It says " + DOC, usage=USAGE))]
    sent, (upstream,), _, outcome = exchange(
        fake, litellm, replies, history, tools=[TOOL], tool_choice="none"
    )
    assert upstream == {**sent, "model": SERVED}
    assert upstream["messages"] == history and upstream["tool_choice"] == "none"
    assert [m.keys() for m in upstream["messages"][2:]] == [
        {"role", "content", "tool_calls"},
        {"role", "tool_call_id", "content"},
    ]
    assert outcome.text == "It says " + DOC and outcome.usage_total == 35


def relayed(reason, param):
    """The proxy's 400 for an inference refusal: a prefixed message, its own code and the
    upstream code and reasons under provider_specific_fields."""
    message = (
        f"litellm.BadRequestError: OpenAIException - {reason}\n\nLiteLLM: model group "
        f"'{ALIAS}' failed with the error above. No fallback was attempted."
    )
    return {
        "error": {
            "message": message,
            "type": "invalid_request_error",
            "param": param,
            "code": "400",
            "provider_specific_fields": {
                "code": "unsupported_field",
                "polyagent": {"reasons": [reason]},
            },
        }
    }


def test_e_strict_rejection_is_relayed(fake, litellm, store):
    _, (upstream,), (status, body), outcome = exchange(
        fake, litellm, [STRICT_REJECTED], tools=[TOOL], tool_choice="auto"
    )
    assert status == 400 and json.loads(body) == relayed(STRICT_REASON, "tools[0].function.strict")
    assert str(outcome) == "strict_unsupported" and upstream["tools"] == [TOOL]
    # A worker fails the run after one upstream request and never retries without strict.
    owner = (uuid4().hex, "sam")
    run = store.enqueue(owner, store.create_session(owner), "strict", "My note?", "agent")
    fake.replies[:] = [STRICT_REJECTED, served(text("fallback"))]
    seen = len(fake.requests)
    assert Worker(store, Gateway(litellm, ALIAS, MASTER), "agent").once()
    assert store.get_run(owner, run)["error"] == "strict_unsupported"
    (request,) = fake.requests[seen:]
    assert request["tools"][0]["function"]["strict"] is True


def test_truncated_call_through_proxy_preserves_usage(fake, litellm, store):
    owner = (uuid4().hex, "sam")
    run = store.enqueue(owner, store.create_session(owner), "cut", "Read", "agent")
    fake.replies[:] = [served(tool_call(ARGS, finish="length", usage=USAGE))]
    assert Worker(store, Gateway(litellm, ALIAS, MASTER), "agent").once()
    assert store.events(owner, run)[-1]["data"] == {"error": "truncated", "usage": 35}


def test_e_parallel_refusal_is_relayed(fake, litellm):
    _, (upstream,), (status, body), outcome = exchange(
        fake, litellm, [PARALLEL_REJECTED], tools=[TOOL], tool_choice="auto"
    )
    assert status == 400 and json.loads(body) == relayed(PARALLEL_REASON, "tools")
    assert str(outcome) == "parallel_tool_calls_unsupported"
    assert upstream["parallel_tool_calls"] is False


def test_f_error_event_without_done(fake, litellm):
    error = {
        "message": "the engine stream ended early",
        "type": "engine_error",
        "param": None,
        "code": "engine_stream_ended_early",
    }
    stream = served(tool_call(ARGS, finish=None), error)
    _, _, (status, body), outcome = exchange(fake, litellm, [stream], tools=[TOOL])
    # The proxy rewrites the event as its own 500 error and adds [DONE].
    *_, relayed, done, end = body.split("\n\n")
    assert status == 200 and (done, end) == ("data: [DONE]", "")
    assert json.loads(relayed[6:])["error"]["code"] == "500"
    assert str(outcome) == "provider_error"


def test_h_openai_provider_needs_a_key(fake, guard):
    seen = len(fake.requests)
    with pytest.raises(GatewayError, match="http_500"):
        Gateway(guard, "keyless", MASTER).complete(MESSAGES, max_tokens=8)
    assert len(fake.requests) == seen


def test_i_hosted_vllm_strips_strict(fake, guard):
    fake.replies[:] = [served(text("x")), served(text("x"))]
    for alias in ("vllm", "prefixed"):
        Gateway(guard, alias, MASTER).complete(MESSAGES, max_tokens=8, tools=[TOOL])
    stripped, kept = fake.requests[-2:]
    function = stripped["tools"][0]["function"]
    assert "strict" not in function and "additionalProperties" not in function["parameters"]
    # An explicit openai provider keeps them even for a model name with that prefix.
    assert kept["tools"] == [TOOL] and kept["model"] == "hosted_vllm/example-chat"


def test_agent_and_local_runs_through_the_proxy(fake, litellm, store):
    owner = (uuid4().hex, "sam")
    name = uuid4().hex
    path = f"/memories/{name}.txt"
    arguments = json.dumps({"path": path, "version": 1})
    store.put_memory(owner, path, DOC, 0)
    sid = store.create_session(owner)
    run = store.enqueue(owner, sid, "agent", "Summarise note " + name, "agent")
    fake.replies[:] = [
        served(tool_call(arguments, content="", usage=USAGE, pieces=4)),
        served(text("Your note says: " + DOC, usage=USAGE)),
    ]
    seen = len(fake.requests)
    assert Worker(store, Gateway(litellm, ALIAS, MASTER), "agent").once()
    approval = store.get_run(owner, run)["approval"]
    assert approval["call"]["path"] == path
    store.decide(owner, approval["id"], approval["digest"], True, by="reader")
    assert Worker(Store(store.dsn), Gateway(litellm, ALIAS, MASTER), "agent").once()
    final = store.get_run(owner, run)
    assert final["status"] == "succeeded" and DOC in final["result"]
    first, follow_up = fake.requests[seen:]
    assert first["tool_choice"] == "auto" and follow_up["tool_choice"] == "none"
    call_id = approval["call"]["id"]
    assert follow_up["messages"][-2:] == [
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
    assert store.events(owner, run)[-1]["data"]["usage"] == 35

    text_run = store.enqueue(owner, store.create_session(owner), "local", "Hello", "local")
    fake.replies[:] = [served(text("Hello back.", usage=USAGE))]
    assert Worker(store, Gateway(litellm, ALIAS, MASTER), "local").once()
    assert store.get_run(owner, text_run)["result"] == "Hello back."
    assert "tools" not in fake.requests[-1] and fake.requests[-1]["max_tokens"] == 512


def test_native_messages_tool_and_result(tmp_path):
    from test_messages import events

    def stream(tool):
        chunks = []
        for event in events(tool):
            if event["type"] == "message_start":
                event["message"].update(
                    id="msg_01", model=profile, stop_reason=None, stop_sequence=None
                )
            chunks.append(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n")
        return "".join(chunks)

    config = tmp_path / "messages.yaml"
    profile = "claude-sonnet-4-5-20250929"
    config.write_text(
        CONFIG.read_text()
        .replace("custom_llm_provider: openai", "custom_llm_provider: anthropic")
        .replace("model: os.environ/INFERENCE_MODEL", "model: " + profile)
    )
    with (
        FakeInference(None, replies=[stream(True), stream(False)], path="/v1/messages") as upstream,
        proxy(config, upstream.url.removesuffix("/v1")) as url,
    ):
        client = Gateway(url, ALIAS, MASTER, wire="messages")
        client.check()
        destination = client.deployment()
        params = {k: destination[k] for k in ("upstream", "deployment")}
        assert destination["profile"] == profile and destination["wire"] == "messages"
        proposal = client.complete(
            MESSAGES, max_tokens=512, tools=[TOOL], tool_choice="auto", **params
        )
        assert proposal.call["name"] == "read_document" and proposal.usage_total == 31
        history = [
            *MESSAGES,
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "bound",
                        "type": "function",
                        "function": {
                            "name": "read_document",
                            "arguments": proposal.call["arguments"],
                        },
                    }
                ],
            },
            {"role": "tool", "content": DOC, "tool_call_id": "bound"},
        ]
        answer = client.complete(
            history, max_tokens=512, tools=[TOOL], tool_choice="none", **params
        )
        assert answer.text == "중간 결과" and answer.usage_total == 31
        first, last = upstream.requests
        for item in (first, last):
            assert item["model"] == profile
            (tool,) = item["tools"]
            assert tool["strict"] is True and tool["input_schema"] == TOOL["function"]["parameters"]
        assert first["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
        assert last["tool_choice"] == {"type": "none"}
        assert last["messages"][-1]["content"] == [
            {"type": "tool_result", "tool_use_id": "bound", "content": DOC}
        ]
