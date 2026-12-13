import json
import traceback

import httpx
import pytest

from polyagent_runtime import gateway
from polyagent_runtime.gateway import Gateway, GatewayError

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


def complete(stream):
    endpoint = client(lambda request: httpx.Response(200, headers=HEADERS, content=stream))
    return endpoint.complete(MESSAGES, max_tokens=8)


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
        assert request.headers["authorization"] == f"Bearer {KEY}"
        assert request.extensions["timeout"]["read"] > 0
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
    assert endpoint.complete(messages, max_tokens=8) == ("Hello 🌍", 7)
    assert paths == [("GET", URL + "/models"), ("POST", URL + "/chat/completions")]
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
    assert complete(stream) == ("Hello", total)


@pytest.mark.parametrize("tokens", [float("nan"), float("inf"), float("-inf")])
def test_nonstandard_json_in_usage_fails_the_completion(tokens):
    stop = event(choices=[choice({}, "stop")], usage={"prompt_tokens": tokens})
    with pytest.raises(GatewayError, match="invalid_json"):
        complete(TEXT + stop + DONE)


def test_litellm_stripped_report_requires_one_matching_final_usage_chunk():
    envelope = {
        "id": "chatcmpl-1",
        "model": "local-text",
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
    assert complete(text + stop + stripped + usage + DONE) == ("Done", 37)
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
    for options in ({"tools": tools}, {"tools": tools, "response_format": {"type": "json_object"}}):
        with pytest.raises(TypeError):
            endpoint.complete(MESSAGES, max_tokens=8, **options)
    for extra in (
        {"role": "tool"},
        {"tool_calls": tools},
        {"content": [{"type": "image_url", "image_url": {}}]},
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
def test_transport_break_after_stop_is_a_sanitized_failure(error):
    def events():
        yield (TEXT + STOP).encode()
        raise error(KEY + MESSAGES[0]["content"])

    endpoint = client(lambda request: httpx.Response(200, headers=HEADERS, content=events()))
    with pytest.raises(GatewayError) as caught:
        endpoint.complete(MESSAGES, max_tokens=8)
    trace = "".join(traceback.format_exception(caught.value))
    assert KEY not in trace
    assert MESSAGES[0]["content"] not in trace


@pytest.mark.parametrize("url", ["http://localhost/v1", "http://127.0.0.1/v1", "http://[::1]/v1"])
def test_loopback_http_is_allowed_but_missing_model_fails(url):
    endpoint = client(lambda request: httpx.Response(200, json={"data": [{"id": "other"}]}), url)
    with pytest.raises(GatewayError, match="model_unavailable"):
        endpoint.check()


@pytest.mark.parametrize("host", ["127.0.0.1", "[::1]"])
def test_direct_loopback_omits_authorization(host):
    def respond(request):
        assert "authorization" not in request.headers
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": MODEL}]})
        return httpx.Response(200, headers=HEADERS, content=TEXT + STOP + DONE)

    endpoint = Gateway(
        f"http://{host}:8000/v1", MODEL, None, transport=httpx.MockTransport(respond)
    )
    endpoint.check()
    assert endpoint.complete(MESSAGES, max_tokens=8) == ("Hello", None)


@pytest.mark.parametrize("url", [URL, "http://localhost/v1", "http://127.0.0.2/v1"])
def test_missing_key_requires_explicit_loopback_address(url):
    with pytest.raises(GatewayError, match="invalid_api_key"):
        Gateway(url, MODEL, None)


@pytest.mark.parametrize("key", [KEY, None])
def test_loopback_only_rejects_remote_hosts_and_hostnames_with_or_without_key(key):
    for host in ("127.0.0.1", "[::1]"):
        Gateway(f"http://{host}:8000/v1", MODEL, key, loopback_only=True)
    for url in (URL, "https://192.0.2.1/v1", "http://localhost/v1", "http://127.0.0.2/v1"):
        with pytest.raises(GatewayError, match="invalid_gateway_url"):
            Gateway(url, MODEL, key, loopback_only=True)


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
