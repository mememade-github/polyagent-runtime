import json
import traceback

import httpx
import pytest
from fake_inference import (
    PARALLEL_REASON,
    PARALLEL_REJECTED,
    STRICT_REJECTED,
    FakeInference,
    chunk,
    sse,
    tool_call,
)

from polyagent_runtime import gateway
from polyagent_runtime.gateway import Gateway, GatewayError
from polyagent_runtime.harness import TOOL

MESSAGES = [{"role": "user", "content": "A private question"}]
MODEL = "test-text"
URL = "https://gateway.invalid/v1"
KEY = "synthetic-credential"
HEADERS = {"Content-Type": "text/event-stream; charset=utf-8"}


def event(**chunk):
    return "data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n"


def choice(delta, finish=None, index=0):
    return {"index": index, "delta": delta, "finish_reason": finish}


TEXT = event(choices=[choice({"content": "Hello"})])
STOP = event(choices=[choice({}, "stop")])
USAGE = event(choices=[], usage={"total_tokens": 7})
REPORT = event(choices=[], polyagent={"profile": MODEL})
DONE = "data: [DONE]\n\n"


def client(handler, url=URL):
    return Gateway(url, MODEL, KEY, transport=httpx.MockTransport(handler))


def complete(stream, **options):
    endpoint = client(lambda request: httpx.Response(200, headers=HEADERS, content=stream))
    return endpoint.complete(MESSAGES, max_tokens=8, **options)


def test_file_key_changes_on_existing_gateway(tmp_path):
    path = tmp_path / "current"
    seen = []

    def respond(request):
        seen.append(request.headers.get("authorization"))
        if seen[-1] is None:
            return httpx.Response(401)
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": MODEL}]})
        return httpx.Response(200, headers=HEADERS, text=TEXT + STOP + USAGE + DONE)

    service = Gateway(URL, MODEL, None, key_file=str(path), transport=httpx.MockTransport(respond))
    path.write_text(KEY)
    path.chmod(0o640)
    service.check()
    new = tmp_path / "new"
    new.write_text("second\n")
    new.chmod(0o600)
    new.replace(path)
    service.complete(MESSAGES, max_tokens=8)
    path.unlink()
    with pytest.raises(GatewayError, match="invalid_api_key"):
        service.complete(MESSAGES, max_tokens=8)
    assert seen == [None, "Bearer " + KEY, "Bearer second"]


def test_key_source_is_exclusive_and_bounded(tmp_path):
    path = tmp_path / "current"
    with pytest.raises(GatewayError, match="invalid_api_key"):
        Gateway(URL, MODEL, KEY, key_file=str(path))
    with pytest.raises(GatewayError, match="invalid_api_key"):
        Gateway(URL, MODEL, None, key_file="current")
    service = Gateway(
        URL, MODEL, None, key_file=str(path), transport=httpx.MockTransport(lambda _: pytest.fail())
    )
    for bad in (b"", b"a\nb", b"x" * 8193, b"\xff"):
        path.write_bytes(bad)
        path.chmod(0o600)
        with pytest.raises(GatewayError, match="invalid_api_key"):
            service.deployment()
    path.write_text(KEY)
    path.chmod(0o644)
    with pytest.raises(GatewayError, match="invalid_api_key"):
        service.deployment()
    path.chmod(0o600)
    path.rename(tmp_path / "other")
    path.symlink_to("other")
    with pytest.raises(GatewayError, match="invalid_api_key"):
        service.deployment()


def test_requests_and_split_stream(caplog):
    messages = [
        {"role": "system", "content": "Answer briefly"},
        {"role": "user", "content": "One"},
        {"role": "assistant", "content": "Two"},
        *MESSAGES,
    ]
    paths = []

    def respond(request):
        paths.append((request.method, str(request.url)))
        assert request.extensions["timeout"]["read"] > 0
        if "authorization" not in request.headers:
            return httpx.Response(401, json={"error": {"message": "key required"}})
        assert request.headers["authorization"] == f"Bearer {KEY}"
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": "other"}, {"id": MODEL}]})
        assert json.loads(request.content) == {
            "model": MODEL,
            "messages": messages,
            "max_tokens": 8,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        assert KEY.encode() not in request.content
        hello = event(choices=[choice({"role": "assistant", "reasoning_content": "private"})])
        world = event(choices=[choice({"content": " 🌍"}, "stop")])
        stream = ": keep-alive\n\n" + hello + TEXT + world + USAGE + REPORT + DONE
        raw = stream.replace("\n", "\r\n").encode()
        return httpx.Response(200, headers=HEADERS, content=(bytes([b]) for b in raw))

    endpoint = client(respond)
    endpoint.check()
    assert endpoint.complete(messages, max_tokens=8) == (
        "Hello 🌍",
        None,
        7,
        "stop",
        gateway.TokenDetail(),
    )
    assert paths == [
        ("GET", URL + "/models"),
        ("GET", URL + "/models"),
        ("POST", URL + "/chat/completions"),
    ]
    assert KEY not in caplog.text
    assert MESSAGES[0]["content"] not in caplog.text


@pytest.mark.parametrize(
    "stream,total",
    [
        (TEXT + STOP + DONE, None),
        (TEXT + STOP + REPORT + DONE, None),
        (TEXT + STOP + event(choices=[], usage=None) + REPORT + DONE, None),
        (TEXT + STOP + event(choices=[], usage={"prompt_tokens": 2}) + DONE, None),
        (TEXT + event(choices=[choice({}, "stop")], usage={"total_tokens": 3}) + DONE, 3),
        (TEXT + STOP + USAGE + DONE, 7),
    ],
)
def test_usage_is_optional(stream, total):
    assert complete(stream)[:4] == ("Hello", None, total, "stop")


@pytest.mark.parametrize(
    "end",
    [
        event(choices=[choice({}, "length")], usage={"total_tokens": 7}),
        event(choices=[choice({}, "length")]) + USAGE,
    ],
)
def test_truncation_keeps_reported_usage(end):
    with pytest.raises(GatewayError, match="truncated") as caught:
        complete(TEXT + end + DONE)
    assert caught.value.usage == 7


@pytest.mark.parametrize("tokens", [float("nan"), float("inf"), float("-inf")])
def test_nonstandard_json_in_usage_fails_the_completion(tokens):
    stop = event(choices=[choice({}, "stop")], usage={"prompt_tokens": tokens})
    with pytest.raises(GatewayError, match="invalid_json"):
        complete(TEXT + stop + DONE)


@pytest.mark.parametrize(
    "extra",
    [
        {"prompt_tokens": True},
        {"prompt_tokens": 4},
        {"prompt_tokens_details": "invalid"},
        {"prompt_tokens_details": {"cached_tokens": 7}},
        {"prompt_tokens_details": {"cached_tokens": False}},
        {"prompt_tokens_details": {"cached_tokens": -1}},
        {"prompt_tokens": None, "prompt_tokens_details": {"cached_tokens": 7}},
    ],
)
def test_unusable_breakdown_never_replaces_the_reported_total(extra):
    usage = {"prompt_tokens": 6, "completion_tokens": 1, "total_tokens": 7, **extra}
    reply = complete(TEXT + STOP + event(choices=[], usage=usage) + DONE)
    assert reply.usage_total == 7 and reply.detail == gateway.TokenDetail(invalid=True)


def test_rejected_and_broken_streams_keep_only_an_unambiguous_measurement():
    usage = {
        "prompt_tokens": 6,
        "completion_tokens": 1,
        "total_tokens": 7,
        "prompt_tokens_details": {"cached_tokens": 4},
    }
    event_usage = event(choices=[], usage=usage)
    for stream in [
        TEXT + STOP + event_usage,
        TEXT + event(choices=[choice({}, "length")]) + event_usage + DONE,
    ]:
        with pytest.raises(GatewayError) as error:
            complete(stream)
        assert error.value.usage == 7 and error.value.detail == gateway.TokenDetail(6, 1, 4)
    with pytest.raises(GatewayError) as error:
        complete(TEXT + STOP + event_usage + USAGE + DONE)
    assert error.value.usage is None and error.value.detail == gateway.TokenDetail()


def test_litellm_stripped_report_requires_one_matching_final_usage_chunk():
    envelope = {
        "id": "chatcmpl-1",
        "model": "local-model",
        "object": "chat.completion.chunk",
        "created": 1710000000,
        "choices": [],
    }
    text = event(**{**envelope, "choices": [choice({"content": "Done"})]})
    stop = event(**{**envelope, "choices": [choice({}, "stop")]})
    stripped = event(**envelope)
    metered = {
        **envelope,
        "usage": {"prompt_tokens": 36, "completion_tokens": 1, "total_tokens": 37},
    }
    usage = event(**metered)
    assert complete(text + stop + stripped + usage + DONE) == (
        "Done",
        None,
        37,
        "stop",
        gateway.TokenDetail(36, 1),
    )
    for stream in (
        text + stripped + stop + usage,
        text + stop + stripped,
        text + stop + stripped + stripped + usage,
        text + stop + stripped + usage + REPORT,
        text + stop + stripped + usage + usage,
        text + stop + stripped + event(**{**metered, "id": "other"}),
        text + stop + stripped + event(**{**metered, "usage": {}}),
        text + stop + stripped + event(**{**metered, "tool_calls": [{}]}),
        text + stop + event(**{**envelope, "id": "other"}) + usage,
        text + stop + event(choices=[]) + usage,
    ):
        with pytest.raises(GatewayError):
            complete(stream + DONE)


@pytest.mark.parametrize(
    "stream",
    [
        DONE,
        STOP + DONE,
        TEXT + DONE,
        TEXT + STOP + USAGE,
        TEXT + STOP + "data: [DONE]\n",
        TEXT + STOP + DONE + DONE,
        TEXT + STOP + DONE + TEXT,
        TEXT + STOP + TEXT + DONE,
        TEXT + STOP + STOP + DONE,
        TEXT + REPORT + STOP + DONE,
        TEXT + STOP + REPORT + REPORT + DONE,
        TEXT + STOP + REPORT + USAGE + DONE,
        TEXT + STOP + USAGE + USAGE + DONE,
        TEXT + STOP + event(choices=[], usage={"total_tokens": -1}) + DONE,
        TEXT + STOP + event(choices=[], usage={"total_tokens": True}) + DONE,
        TEXT + STOP + event(choices=[], usage={"total_tokens": "1"}) + DONE,
        TEXT + STOP + event(error={"message": "interrupted"}) + DONE,
        TEXT + STOP + "event: error\ndata: {}\n\n" + DONE,
        TEXT + "data: {\n\n" + STOP + DONE,
        TEXT + 'data: {"error":true,"error":null}\n\n' + STOP + DONE,
        TEXT + event(choices=[choice({}, "length")]) + DONE,
        TEXT + event(choices=[choice({}, "content_filter")]) + DONE,
        TEXT + event(choices=[choice({}, "stop", index=1)]) + DONE,
        TEXT + event(choices=[choice({}, "stop"), choice({}, "stop")]) + DONE,
        TEXT + event(choices=[choice({"role": "tool"}, "stop")]) + DONE,
        TEXT + event(choices=[choice({"content": ["audio"]}, "stop")]) + DONE,
        TEXT + event(choices=[choice({"refusal": "declined"}, "stop")]) + DONE,
        event(id="1", choices=[choice({"content": "one"})])
        + event(id="2", choices=[choice({}, "stop")])
        + DONE,
    ],
)
def test_invalid_stream_never_returns_partial_text(stream):
    with pytest.raises(GatewayError):
        complete(stream)


@pytest.mark.parametrize("finish", ["stop", "tool_calls", "length", None])
@pytest.mark.parametrize("arguments", ["{}", "{"])
def test_even_a_named_call_ending_in_stop_is_not_text(finish, arguments):
    call = {"id": "1", "index": 0, "function": {"name": "lookup", "arguments": arguments}}
    delta = {"tool_calls": [call], "content": "Proceed"}
    stream = event(choices=[choice(delta, finish)]) + (STOP if finish is None else "") + DONE
    with pytest.raises(GatewayError, match="tools_unsupported"):
        complete(stream)


def test_tool_options_and_routing_fields_cannot_be_forwarded():
    endpoint = client(lambda request: pytest.fail("unsupported request sent"))
    tools = [{"type": "function", "function": {"name": "lookup", "strict": True}}]
    with pytest.raises(GatewayError, match="invalid_tool_choice"):
        endpoint.complete(MESSAGES, max_tokens=8, tool_choice="auto")
    for extra in (
        {"role": "tool"},
        {"role": "tool", "tool_call_id": "1"},
        {"tool_calls": tools},
        {"content": [{"type": "image_url", "image_url": {}}]},
        {"response_format": {"type": "json_object"}},
        {"tags": ["external"]},
        {"model": "external"},
        {"tenant_id": "other"},
    ):
        with pytest.raises(GatewayError):
            endpoint.complete([{**MESSAGES[0], **extra}], max_tokens=8)
    for invalid in (0, -1, True, 1.5):
        with pytest.raises(GatewayError):
            endpoint.complete(MESSAGES, max_tokens=invalid)


@pytest.mark.parametrize("status", [302, 400, 401, 404, 429, 503])
def test_http_errors_do_not_redirect_retry_or_expose_content(status):
    seen = []

    def respond(request):
        seen.append(str(request.url))
        return httpx.Response(
            status,
            headers={"Location": "https://other.invalid/v1"},
            json={"error": {"message": KEY + MESSAGES[0]["content"]}},
        )

    with pytest.raises(GatewayError) as caught:
        client(respond).complete(MESSAGES, max_tokens=8)
    assert str(caught.value) == f"http_{status}"
    assert seen == [URL + "/chat/completions"]


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.RemoteProtocolError])
@pytest.mark.parametrize("metering,expected", [("", None), (USAGE, 7), (USAGE[:-1], None)])
def test_transport_break_after_stop_is_a_sanitized_failure(error, metering, expected):
    def events():
        yield (TEXT + STOP + metering).encode()
        raise error(KEY + MESSAGES[0]["content"])

    endpoint = client(lambda request: httpx.Response(200, headers=HEADERS, content=events()))
    with pytest.raises(GatewayError) as caught:
        endpoint.complete(MESSAGES, max_tokens=8)
    assert caught.value.usage == expected
    trace = "".join(traceback.format_exception(caught.value))
    assert KEY not in trace
    assert MESSAGES[0]["content"] not in trace


@pytest.mark.parametrize("url", ["http://localhost/v1", "http://127.0.0.1/v1", "http://[::1]/v1"])
def test_loopback_http_is_allowed_but_missing_model_fails(url):
    seen = []

    def models(request):
        seen.append(request.headers.get("authorization"))
        if seen[-1] is None:
            return httpx.Response(401)
        return httpx.Response(200, json={"data": [{"id": "other"}]})

    with pytest.raises(GatewayError, match="model_unavailable"):
        client(models, url).check()
    assert seen == [None, f"Bearer {KEY}"]


@pytest.mark.parametrize("status", [200, 302, 403, 500])
def test_gateway_never_sends_key_without_a_challenge(status):
    seen = []

    def direct(request):
        seen.append(request.headers.get("authorization"))
        return httpx.Response(status, json={"data": [{"id": MODEL}]})

    with pytest.raises(GatewayError, match="gateway_unauthenticated"):
        client(direct, "http://127.0.0.1:8000/v1").check()
    assert seen == [None]


def test_gateway_requires_a_valid_key():
    with FakeInference(KEY, MODEL) as fake:
        Gateway(fake.url, MODEL, KEY).check()
        with pytest.raises(GatewayError, match="http_401"):
            Gateway(fake.url, MODEL, "wrong-" + KEY).check()


@pytest.mark.parametrize("url", [URL, "http://localhost/v1", "http://127.0.0.1/v1"])
def test_missing_key_is_always_refused(url):
    with pytest.raises(GatewayError, match="invalid_api_key"):
        Gateway(url, MODEL, None)


def test_http_only_for_loopback_or_single_label_hosts():
    for url in (
        "http://127.0.0.1:4000/v1",
        "http://127.0.0.2/v1",
        "http://[::1]/v1",
        "http://localhost/v1",
        "http://litellm:4000/v1",
        "https://192.0.2.1/v1",
        URL,
    ):
        Gateway(url, MODEL, KEY)
    for url in (
        "http://192.0.2.1/v1",
        "http://10.0.0.1/v1",
        "http://gateway.invalid/v1",
        "http://2130706433/v1",
        "http://0x7f000001/v1",
        "http://-proxy/v1",
    ):
        with pytest.raises(GatewayError, match="invalid_gateway_url"):
            Gateway(url, MODEL, KEY)


@pytest.mark.parametrize("key", ["", " ", "test\nkey", "test key", 1])
def test_invalid_key_never_enables_direct_mode(key):
    with pytest.raises(GatewayError, match="invalid_api_key"):
        Gateway("http://127.0.0.1/v1", MODEL, key)


@pytest.mark.parametrize(
    "url",
    [
        "http://gateway.invalid/v1",
        "http://localhost.example/v1",
        "http://127.0.0.1:0/v1",
        "http://[::1]:65536/v1",
        "ftp://localhost/v1",
        "https://user:pass@gateway.invalid/v1",
        URL + "?secret=1",
        URL + "#fragment",
        URL + "/messages",
    ],
)
def test_rejects_unsafe_configuration(url):
    with pytest.raises(GatewayError, match="invalid_gateway_url"):
        Gateway(url, MODEL, KEY)


def test_size_and_read_deadline(monkeypatch):
    monkeypatch.setattr(gateway, "_MAX_BYTES", 512)
    with pytest.raises(GatewayError, match="response_too_large"):
        complete("x" * 513)
    endpoint = client(lambda request: pytest.fail("oversized request sent"))
    with pytest.raises(GatewayError, match="request_too_large"):
        endpoint.complete([{"role": "user", "content": "x" * 513}], max_tokens=1)
    ticks = iter([0, 61])
    monkeypatch.setattr(gateway, "monotonic", lambda: next(ticks))
    with pytest.raises(GatewayError, match="timeout"):
        complete(TEXT + STOP + DONE)


ARGS = '{"path": "/memories/note.txt", "version": 1}'
CALL = {"id": "call-1", "name": "read_document", "arguments": ARGS}


def test_required_sends_one_strict_chat_function_and_preserves_its_identity():
    sent = []

    def respond(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, headers=HEADERS, content=tool_call(ARGS, pieces=3))

    result = client(respond).complete(MESSAGES, max_tokens=8, tools=[TOOL], tool_choice="required")
    (request,) = sent
    assert request["tool_choice"] == "required" and request["parallel_tool_calls"] is False
    assert request["tools"] == [TOOL] and result.call == CALL

    def unexpected(request):
        pytest.fail("unrepresentable choice reached transport")

    for tools in (None, [], [TOOL, TOOL], [{"type": "function", "function": {"strict": True}}]):
        with pytest.raises(GatewayError, match="invalid_tool"):
            client(unexpected).complete(MESSAGES, max_tokens=8, tools=tools, tool_choice="required")
    messages = Gateway(URL, MODEL, KEY, transport=httpx.MockTransport(unexpected), wire="messages")
    with pytest.raises(GatewayError, match="invalid_tool_choice"):
        messages.complete(
            MESSAGES,
            max_tokens=8,
            tools=[TOOL],
            tool_choice="required",
            deployment="d",
            upstream=URL,
        )


@pytest.mark.parametrize(
    "stream,code",
    [
        (TEXT + STOP + USAGE + DONE, "invalid_tool_call"),
        (tool_call(ARGS, name="other", usage={"total_tokens": 7}), "invalid_tool_call"),
        (tool_call(ARGS, call_id="", usage={"total_tokens": 7}), "invalid_tool_call"),
        (tool_call(ARGS, finish="length", usage={"total_tokens": 7}), "truncated"),
        (
            event(choices=[choice({"tool_calls": [{"index": 0}, {"index": 1}]}, "tool_calls")])
            + USAGE
            + DONE,
            "parallel_calls",
        ),
    ],
)
def test_required_rejects_an_unusable_reply_without_retry(stream, code):
    sent = []

    def respond(request):
        sent.append(request)
        return httpx.Response(200, headers=HEADERS, content=stream)

    with pytest.raises(GatewayError, match=code) as failure:
        client(respond).complete(MESSAGES, max_tokens=8, tools=[TOOL], tool_choice="required")
    assert failure.value.usage == 7 and len(sent) == 1


def test_tool_stream_variants():
    tools = {"tools": [TOOL], "tool_choice": "auto"}
    # A valid call split across chunks, ending in tool_calls or (some engines) stop.
    assert complete(tool_call(ARGS, pieces=5), **tools) == (
        "",
        CALL,
        None,
        "tool_calls",
        gateway.TokenDetail(),
    )
    assert complete(tool_call(ARGS, finish="stop"), **tools) == (
        "",
        CALL,
        None,
        "stop",
        gateway.TokenDetail(),
    )
    # Content next to a call may be null or empty. Text beside a call is returned, not replayed.
    for content in (None, ""):
        assert complete(tool_call(ARGS, content=content), **tools).call == CALL
    assert complete(tool_call(ARGS, content="Reading."), **tools).text == "Reading."
    # A proxy may repeat id, type and name as null in continuation chunks.
    nulls = {"index": 0, "id": None, "type": None, "function": {"name": None, "arguments": "}"}}
    head = tool_call(ARGS[:-1], finish=None).rsplit("data: ", 2)[0]
    stream = head + sse(chunk({"tool_calls": [nulls]}), chunk(finish="tool_calls"))
    assert complete(stream, **tools).call == CALL

    cut = {"prompt_tokens": 9, "completion_tokens": 8, "total_tokens": 17}
    second = {"index": 1, "id": "call-2", "type": "function", "function": {"name": "read_document"}}
    for stream, code in (
        # A cut call can look complete. The reported token count shows the cut.
        (tool_call("{}", finish="stop", usage=cut), "truncated"),
        (tool_call(ARGS, finish="length"), "truncated"),
        (head + sse(chunk({"tool_calls": [second]}), chunk(finish="tool_calls")), "parallel_calls"),
        (sse(chunk({"tool_calls": [second]}), chunk(finish="tool_calls")), "parallel_calls"),
        (
            tool_call(ARGS, finish=None).rsplit("data: ", 2)[0]
            + 'event: error\ndata: {"error": {"message": "engine stopped"}}\n\n',
            "provider_error",
        ),
        (
            tool_call(ARGS, finish=None).rsplit("data: ", 2)[0]
            + sse({"error": {"message": "engine stopped"}}, done=False),
            "provider_error",
        ),
        (tool_call(ARGS, call_id=None), "invalid_tool_call"),
        (tool_call(ARGS, name=None), "invalid_tool_call"),
        (
            sse(chunk({"tool_calls": [{"index": 0, "function": {"arguments": {"path": 1}}}]})),
            "invalid_tool_call",
        ),
        (
            sse(chunk({"function_call": {"name": "read_document", "arguments": "{}"}}, "stop")),
            "legacy_function_call",
        ),
        (sse(chunk({"content": "No call"}, "tool_calls")), "invalid_tool_call"),
        (
            tool_call(ARGS).replace('"id": "call-1"', '"id": "call-1", "extra": 1', 1),
            "invalid_tool_call",
        ),
    ):
        with pytest.raises(GatewayError, match=code) as caught:
            complete(stream, **tools)
        if code == "truncated" and "usage" in stream:
            assert caught.value.usage == 17
    # Without tools, any tool-call delta is refused as before.
    with pytest.raises(GatewayError, match="tools_unsupported"):
        complete(tool_call(ARGS))
    with pytest.raises(GatewayError, match="incomplete_choice"):
        complete(sse(chunk({"content": "x"}, "tool_calls")))


def litellm_tool_stream(later):
    """The shape LiteLLM 1.113.3 (openai/ provider) returned for an inference tool call."""
    envelope = {
        "id": "chatcmpl-1",
        "created": 1710000000,
        "model": "local-model",
        "object": "chat.completion.chunk",
    }
    first = {"id": "call-1", "function": {"arguments": "", "name": "read_document"}}
    deltas = [{"role": "assistant", "tool_calls": [{**first, "type": "function", "index": 0}]}]
    for piece in (ARGS[:15], ARGS[15:30], ARGS[30:]):
        deltas.append({"tool_calls": [{"function": {"arguments": piece}, **later, "index": 0}]})
    usage = {"completion_tokens": 5, "prompt_tokens": 30, "total_tokens": 35}
    return (
        "".join(event(**envelope, choices=[choice(d)]) for d in deltas)
        + event(**envelope, choices=[choice({}, "tool_calls")])
        # The inference report chunk without its polyagent field, then the usage.
        + event(**envelope, choices=[])
        + event(**envelope, choices=[], usage=usage)
        + DONE
    )


def test_litellm_repeats_the_call_type_on_every_chunk():
    tools = {"tools": [TOOL], "tool_choice": "auto"}
    stream = litellm_tool_stream({"type": "function"})
    assert complete(stream, **tools) == ("", CALL, 35, "tool_calls", gateway.TokenDetail(30, 5))
    # Only the same type may repeat. A changed type or a repeated id is not one call.
    for later in ({"type": "custom"}, {"type": "function", "id": "call-1"}):
        with pytest.raises(GatewayError, match="invalid_tool_call"):
            complete(litellm_tool_stream(later), **tools)


def test_request_carries_strict_and_exact_message_keys():
    seen = []

    def respond(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, headers=HEADERS, content=TEXT + STOP + DONE)

    endpoint = client(respond)
    wire_call = {
        "id": "c",
        "type": "function",
        "function": {"name": "read_document", "arguments": ARGS},
    }
    history = [
        *MESSAGES,
        {"role": "assistant", "content": "", "tool_calls": [wire_call]},
        {"role": "tool", "tool_call_id": "c", "content": "Meeting at 10:30."},
    ]
    endpoint.complete(history, max_tokens=8, tools=[TOOL], tool_choice="none")
    (request,) = seen
    assert request["tools"] == [TOOL] and request["tools"][0]["function"]["strict"] is True
    assert request["parallel_tool_calls"] is False and request["tool_choice"] == "none"
    assert set(request) == {
        "messages",
        "model",
        "max_tokens",
        "stream",
        "stream_options",
        "tools",
        "parallel_tool_calls",
        "tool_choice",
    }
    assert request["messages"] == history
    assert "name" not in request["messages"][-1]

    # Strict cannot be switched off, omitted or replaced by a truthy value.
    loose = []
    for strict in (False, None, 1, "true"):
        loose.append({**TOOL, "function": {**TOOL["function"], "strict": strict}})
    loose.append({**TOOL, "function": {k: v for k, v in TOOL["function"].items() if k != "strict"}})
    for definition in loose:
        with pytest.raises(GatewayError, match="strict_required"):
            endpoint.complete(MESSAGES, max_tokens=8, tools=[TOOL, definition])
    # Tool messages and calls need exact keys, and no tool messages without tools.
    for message in (
        {"role": "tool", "tool_call_id": "c", "content": "x", "name": "read_document"},
        {"role": "tool", "content": "x"},
        {"role": "assistant", "content": None, "tool_calls": [wire_call]},
        {"role": "assistant", "content": "", "tool_calls": []},
        {"role": "assistant", "content": "", "tool_calls": [{**wire_call, "index": 0}]},
        {"role": "assistant", "content": "", "tool_calls": [{**wire_call, "type": "custom"}]},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{**wire_call, "function": {"name": "x", "arguments": {}}}],
        },
    ):
        with pytest.raises(GatewayError, match="invalid_messages"):
            endpoint.complete([*MESSAGES, message], max_tokens=8, tools=[TOOL])
    with pytest.raises(GatewayError, match="invalid_messages"):
        endpoint.complete(history, max_tokens=8)
    assert len(seen) == 1


@pytest.mark.parametrize(
    "error,code",
    [
        (STRICT_REJECTED[1], "strict_unsupported"),
        # LiteLLM can drop param and quote the upstream answer in its message.
        (
            {
                "error": {
                    "message": "BadRequest - tools[2].function.strict: true is not supported",
                    "param": None,
                    "code": "400",
                }
            },
            "strict_unsupported",
        ),
        (PARALLEL_REJECTED[1], "parallel_tool_calls_unsupported"),
        # Through LiteLLM: a prefixed message and the upstream code moved aside.
        (
            {
                "error": {
                    "message": "litellm.BadRequestError: OpenAIException - " + PARALLEL_REASON,
                    "type": "invalid_request_error",
                    "param": "tools",
                    "code": "400",
                    "provider_specific_fields": {"code": "unsupported_field"},
                }
            },
            "parallel_tool_calls_unsupported",
        ),
        ({"error": {"message": "strictly invalid", "param": "messages"}}, "http_400"),
        ({"error": {"message": "parallel tool calls are off", "param": "tools"}}, "http_400"),
        ({"error": "unparsed"}, "http_400"),
    ],
)
def test_refused_tool_fields_are_named_without_the_body(error, code, caplog):
    def respond(request):
        return httpx.Response(400, json=error)

    with pytest.raises(GatewayError) as caught:
        client(respond).complete(MESSAGES, max_tokens=8, tools=[TOOL])
    assert str(caught.value) == code and caught.value.usage is None
    assert "not supported" not in caplog.text and "not honoured" not in caplog.text
    # More than 8 KiB is not read whole, so it cannot be parsed.
    padded = {**STRICT_REJECTED[1], "padding": "x" * 9000}
    with pytest.raises(GatewayError, match="http_400"):
        client(lambda r: httpx.Response(400, json=padded)).complete(
            MESSAGES, max_tokens=8, tools=[TOOL]
        )


def test_auto_zero_temperature_follows_the_selected_chat_deployment():
    selected = "a" * 64
    sent = []

    def respond(request):
        data = json.loads(request.content)
        sent.append(data)
        headers = {
            **HEADERS,
            "x-litellm-model-id": data["model"],
            "x-litellm-model-api-base": URL,
            "x-litellm-attempted-retries": "0",
            "x-litellm-attempted-fallbacks": "0",
        }
        body = tool_call(ARGS) if data.get("tool_choice") == "required" else TEXT + STOP + DONE
        return httpx.Response(200, headers=headers, content=body)

    opted_in_alternate = Gateway(
        URL,
        MODEL,
        KEY,
        transport=httpx.MockTransport(respond),
        auto_zero_deployment=selected,
    )
    alternate = client(respond)
    primary = Gateway(
        URL,
        MODEL,
        KEY,
        transport=httpx.MockTransport(respond),
        alternate=alternate,
        auto_zero_deployment=selected,
    )
    assert (
        opted_in_alternate.sampling_temperature(
            tools=[TOOL], tool_choice="auto", deployment=selected
        )
        == 0.0
    )
    assert (
        opted_in_alternate.sampling_temperature(
            tools=[TOOL], tool_choice="auto", deployment=selected, alternate=True
        )
        is None
    )
    for service, deployment, tools, choice, is_alternate in [
        (primary, selected, [TOOL], "auto", False),
        (primary, "b" * 64, [TOOL], "auto", False),
        (primary, None, [TOOL], "auto", False),
        (primary, selected, [TOOL], "none", False),
        (primary, selected, [TOOL], "required", False),
        (primary, selected, [TOOL], None, False),
        (primary, selected, None, None, False),
        (alternate, selected, [TOOL], "auto", False),
        (opted_in_alternate, selected, [TOOL], "auto", True),
    ]:
        service.complete(
            MESSAGES,
            max_tokens=8,
            deployment=deployment,
            upstream=URL if deployment else None,
            tools=tools,
            tool_choice=choice,
            alternate=is_alternate,
        )
    assert sent[0]["temperature"] == 0.0 and sent[0]["tools"] == [TOOL]
    assert all("temperature" not in message for message in sent[1:])
    assert sent[5]["tools"] == [TOOL] and "tool_choice" not in sent[5]
    assert sent[8]["tools"] == [TOOL] and sent[8]["tool_choice"] == "auto"
    for invalid in ("alias", "", "A" * 64, 123):
        with pytest.raises(GatewayError, match="invalid_deployment"):
            Gateway(URL, MODEL, KEY, auto_zero_deployment=invalid)


def test_cli_route_scopes_auto_zero_deployment_and_surfaces_invalid_value(monkeypatch):
    import sys

    from polyagent_runtime import cli

    selected = "a" * 64
    msg_stream = (
        'event: message_start\ndata: {"type":"message_start","message":{"id":"m1","type":"message",'
        f'"role":"assistant","content":[],"model":"{selected}","stop_reason":null,'
        '"usage":{"input_tokens":5,"output_tokens":0}}}\n\n'
        'event: content_block_start\ndata: {"type":"content_block_start","index":0,'
        '"content_block":{"type":"text","text":""}}\n\n'
        'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,'
        '"delta":{"type":"text_delta","text":"ok"}}\n\n'
        'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
        'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},'
        '"usage":{"output_tokens":2}}\n\n'
        'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    )
    base = {
        "RUNTIME_BASE_URL": URL,
        "RUNTIME_MODEL": MODEL,
        "RUNTIME_GATEWAY_KEY": KEY,
        "RUNTIME_AUTO_ZERO_DEPLOYMENT": selected,
        "RUNTIME_ALTERNATE_URL": "https://alternate.invalid/v1",
        "RUNTIME_ALTERNATE_KEY": "alt-key",
    }
    cases = [
        ("agent", "messages", "auto", False, False),
        ("local", "chat", "auto", False, False),
        ("agent", "chat", None, False, False),
        ("agent", "chat", "auto", True, False),
        ("agent", "chat", "auto", False, True),
    ]
    for mode, wire, choice, use_alt, expect_temp in cases:
        seen = []

        def respond(request, wire=wire, seen=seen):
            data = json.loads(request.content)
            seen.append(data)
            upstream = "https://gateway.invalid" if wire == "messages" else URL
            headers = {
                **HEADERS,
                "x-litellm-model-id": selected,
                "x-litellm-model-api-base": upstream,
                "x-litellm-attempted-retries": "0",
                "x-litellm-attempted-fallbacks": "0",
            }
            return httpx.Response(
                200,
                headers=headers,
                content=msg_stream if wire == "messages" else TEXT + STOP + DONE,
            )

        with monkeypatch.context() as env:
            for k in list(cli.os.environ):
                if k.startswith("RUNTIME_"):
                    env.delenv(k)
            for k, v in {**base, "RUNTIME_MODE": mode, "RUNTIME_WIRE": wire}.items():
                env.setenv(k, v)
            _, routed = cli.route()
            target = routed.alternate if use_alt else routed
            target._transport = httpx.MockTransport(respond)
            upstream = "https://gateway.invalid" if wire == "messages" else URL
            target.complete(
                MESSAGES,
                max_tokens=8,
                tools=[TOOL],
                tool_choice=choice,
                deployment=selected,
                upstream=upstream,
            )
            assert len(seen) == 1
            assert ("temperature" in seen[0]) is expect_temp
            if expect_temp:
                assert seen[0]["temperature"] == 0.0

    for bad in ("", "alias"):
        with monkeypatch.context() as env:
            for k in list(cli.os.environ):
                if k.startswith("RUNTIME_"):
                    env.delenv(k)
            for k, v in {
                **base,
                "RUNTIME_MODE": "agent",
                "RUNTIME_AUTO_ZERO_DEPLOYMENT": bad,
            }.items():
                env.setenv(k, v)
            env.setattr(sys, "argv", ["polyagent-runtime", "inspect-deployment"])
            with pytest.raises(SystemExit) as caught:
                cli.main()
            assert "invalid_deployment" in str(caught.value)
