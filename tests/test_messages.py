"""Check the native Messages request and stream at the proxy boundary."""

import json

import httpx
import pytest

from polyagent_runtime.gateway import Gateway, GatewayError, TokenDetail
from polyagent_runtime.harness import TOOL

MODEL = "2" * 64
ENDPOINT = "https://service"
TARGET = {"deployment": MODEL, "upstream": ENDPOINT}
MSG = [{"role": "system", "content": "do this"}, {"role": "user", "content": "read"}]
ARGS = '{"path":"/memories/note.txt","version":1}'
HEADERS = {
    "content-type": "text/event-stream",
    "x-litellm-model-id": MODEL,
    "x-litellm-model-api-base": ENDPOINT,
    "x-litellm-attempted-retries": "0",
    "x-litellm-attempted-fallbacks": "0",
}


def events(tool=False):
    message = {
        "type": "message",
        "role": "assistant",
        "content": [],
        "model": MODEL,
        "usage": {
            "input_tokens": 13,
            "output_tokens": 1,
            "cache_read_input_tokens": 7,
            "cache_creation_input_tokens": 2,
        },
    }
    block = (
        {"type": "tool_use", "name": "read_document", "id": "receipt", "input": {}}
        if tool
        else {"type": "text", "text": ""}
    )
    parts = [ARGS[:5], ARGS[5:]] if tool else ["중간", " 결과"]
    yield {"type": "message_start", "message": message}
    yield {"type": "content_block_start", "index": 0, "content_block": block}
    for part in parts:
        delta = (
            {"type": "input_json_delta", "partial_json": part}
            if tool
            else {"type": "text_delta", "text": part}
        )
        yield {"type": "content_block_delta", "index": 0, "delta": delta}
        yield {"type": "ping"}
    yield {"type": "content_block_stop", "index": 0}
    yield {
        "type": "message_delta",
        "delta": {"stop_reason": "tool_use" if tool else "end_turn"},
        "usage": {"output_tokens": 9},
    }
    yield {"type": "message_stop"}


class Chunks(httpx.SyncByteStream):
    def __init__(self, rows):
        self.rows = rows

    def __iter__(self):
        for row in self.rows:
            packet = f"event: {row['type']}\r\ndata: {json.dumps(row, ensure_ascii=False)}\r\n\r\n".encode()
            for i in range(0, len(packet), 3):
                yield packet[i : i + 3]


def build(rows, headers=HEADERS):
    seen = []

    def respond(request):
        assert (
            request.url.path == "/v1/messages"
            and request.headers["anthropic-version"] == "2023-06-01"
        )
        seen.append(json.loads(request.content))
        return httpx.Response(200, headers=headers, stream=Chunks(rows))

    return Gateway(
        "https://gateway/v1",
        "local",
        "unused",
        transport=httpx.MockTransport(respond),
        wire="messages",
    ), seen


def test_two_calls():
    propose, wire = build(events(True))
    call = propose.complete(MSG, tools=[TOOL], tool_choice="auto", max_tokens=99, **TARGET)
    assert wire[0]["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert wire[0]["tools"][0]["strict"] is True
    assert wire[0]["tools"][0]["input_schema"] == TOOL["function"]["parameters"]
    assert call.call == {"name": "read_document", "id": "receipt", "arguments": ARGS}
    assert call.usage_total == 31 and call.detail == TokenDetail(22, 9, 7)
    history = [
        *MSG,
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "bound",
                    "type": "function",
                    "function": {"name": "read_document", "arguments": ARGS},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "bound", "content": "proof"},
    ]
    answer, wire = build(events())
    text = []
    out = answer.complete(
        history, tools=[TOOL], tool_choice="none", on_text=text.append, max_tokens=99, **TARGET
    )
    assert text == ["중간", " 결과"] and out.text == "중간 결과" and out.usage_total == 31
    assert wire[0]["messages"][-1]["content"] == [
        {"type": "tool_result", "tool_use_id": "bound", "content": "proof"}
    ]
    assert wire[0]["tool_choice"] == {"type": "none"}
    history[-1]["tool_call_id"] = "different"
    with pytest.raises(GatewayError, match="invalid_messages"):
        answer.complete(history, tools=[TOOL], max_tokens=99, **TARGET)
    assert len(wire) == 1


@pytest.mark.parametrize(
    "reason",
    [
        "wrong_route",
        "duplicate",
        "unsupported",
        "none",
        "after_stop",
        "missing_stop",
        "index",
        "reached_limit",
        "usage",
        "invalid_type",
        "different_model",
    ],
)
def test_refuse(reason):
    rows = list(events(reason in ("none", "duplicate")))
    headers = HEADERS.copy()
    if reason == "wrong_route":
        headers["x-litellm-attempted-fallbacks"] = "1"
    if reason == "duplicate":
        extra = [{**r, "index": 1} if "index" in r else r for r in rows[1:-2]]
        rows[-2:-2] = extra
    if reason == "unsupported":
        rows[1]["content_block"]["type"] = "server_tool_use"
    if reason == "after_stop":
        rows.append(rows[-1])
    if reason == "missing_stop":
        rows.pop()
    if reason == "index":
        rows[1]["index"] = 1
    if reason == "usage":
        rows[-2]["usage"]["input_tokens"] = 1
    if reason == "invalid_type":
        rows[-2]["usage"]["output_tokens"] = True
    if reason == "different_model":
        rows[0]["message"]["model"] = "another"
    client, seen = build(rows, headers)
    with pytest.raises(GatewayError) as stopped:
        client.complete(
            MSG,
            tools=[TOOL],
            tool_choice="none" if reason == "none" else "auto",
            max_tokens=9 if reason == "reached_limit" else 100,
            **TARGET,
        )
    assert len(seen) == 1 and stopped.value.usage == (
        None if reason in ("usage", "invalid_type") else 31
    )


def test_requires_deployment_and_exact_strict_schema():
    client, seen = build(events())
    with pytest.raises(GatewayError, match="invalid_deployment"):
        client.complete(MSG, max_tokens=64)
    with pytest.raises(GatewayError, match="strict_required"):
        client.complete(
            MSG,
            max_tokens=64,
            tools=[{**TOOL, "function": {**TOOL["function"], "strict": False}}],
            **TARGET,
        )
    assert not seen


def test_unfinished_partial_and_conflicting_reports():
    rows = list(events())
    fragments = []
    client, _ = build(rows[:-1])
    with pytest.raises(GatewayError, match="incomplete_stream") as failure:
        client.complete(MSG, max_tokens=99, on_text=fragments.append, **TARGET)
    assert fragments == ["중간", " 결과"]
    assert failure.value.usage == 31
    rows.insert(-1, {**rows[-2], "usage": {"output_tokens": 40}})
    client, _ = build(rows)
    with pytest.raises(GatewayError) as failure:
        client.complete(MSG, max_tokens=99, **TARGET)
    assert failure.value.usage is None


def test_profile_binding():
    from test_authorization import rules

    from polyagent_runtime.authorization import Rules

    policy = rules("https://gateway/v1").model_dump()
    record = policy["targets"]["local"]
    record.update(wire="messages", upstream=ENDPOINT)
    admitted = Rules.model_validate(policy)
    dest = admitted.targets["local"].model_dump(exclude={"external", "vision"})
    assert admitted.resolve(dest) == "local"
    dest.pop("wire")
    assert admitted.resolve(dest) is None
    for update in ({"vision": True}, {"upstream": ENDPOINT + "/v1"}, {"external": True}):
        with pytest.raises(ValueError):
            Rules.model_validate(
                {**policy, "network": "offline", "targets": {"local": {**record, **update}}}
            )
