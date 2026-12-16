"""The governed Messages wire uses the same normalized dialogue and tool grants."""

from .gateway import Completion, GatewayError, TokenDetail, _object


def _require(condition, code="invalid_stream"):
    if not condition:
        raise GatewayError(code)


def encode(request):
    body = {k: request[k] for k in ("model", "stream", "max_tokens")}
    system = []
    messages = []
    pending = None
    for item in request["messages"]:
        role = item["role"]
        content = item["content"]
        if pending:
            _require(role == "tool" and item.get("tool_call_id") == pending, "invalid_messages")
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": pending, "content": content}
                    ],
                }
            )
            pending = None
        elif role in ("system", "developer"):
            _require(not messages, "invalid_messages")
            system.append({"type": "text", "text": content})
        elif calls := item.get("tool_calls"):
            _require(len(calls) == 1 and role == "assistant" and calls[0]["id"], "invalid_messages")
            pending = calls[0]["id"]
            fn = calls[0]["function"]
            blocks = [{"type": "text", "text": content}] if content else []
            blocks.append(
                {
                    "type": "tool_use",
                    "id": pending,
                    "name": fn["name"],
                    "input": _object(fn["arguments"]),
                }
            )
            messages.append({"role": "assistant", "content": blocks})
        else:
            _require(role in ("assistant", "user") and content, "invalid_messages")
            messages.append({"role": role, "content": content})
    _require(not pending and messages and messages[0]["role"] == "user", "invalid_messages")
    body["messages"] = messages
    if system:
        body["system"] = system
    if "tools" in request:
        tools = []
        for spec in request["tools"]:
            fn = spec["function"]
            _require(
                spec.keys() == {"type", "function"}
                and fn.keys() <= {"name", "parameters", "strict", "description"}
                and {"name", "parameters", "strict"} <= fn.keys()
                and fn["strict"] is True,
                "invalid_tools",
            )
            tools.append(
                {
                    "name": fn["name"],
                    "input_schema": fn["parameters"],
                    "strict": True,
                    **({"description": fn["description"]} if "description" in fn else {}),
                }
            )
        body["tools"] = tools
        body["tool_choice"] = (
            {"type": "none"}
            if request.get("tool_choice") == "none"
            else {"type": "auto", "disable_parallel_tool_use": True}
        )
    return body


def frames(packet):
    name = None
    data = []
    for line in packet.replace("\r\n", "\n").split("\n")[:-1]:
        if line.startswith(":"):
            continue
        if line.startswith("event:") and name is None:
            name = line[6:].strip()
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif not line:
            if not data and name is None:
                continue
            value = _object("\n".join(data))
            _require(name and value.get("type") == name)
            yield value
            name = None
            data = []
        else:
            raise GatewayError("invalid_stream")


def _count(value):
    _require(type(value) is int and 0 <= value <= 2**31 - 1, "invalid_usage")
    return value


def _usage(start, end):
    _require(isinstance(start, dict) and isinstance(end, dict), "invalid_usage")
    inputs = 0
    for field in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
        n = _count(start.get(field, None if field == "input_tokens" else 0))
        if field in end:
            _require(_count(end[field]) == n, "invalid_usage")
        inputs += n
    output = _count(end.get("output_tokens"))
    _require(output >= _count(start.get("output_tokens", 0)), "invalid_usage")
    return inputs + output, TokenDetail(inputs, output, start.get("cache_read_input_tokens", 0))


def received(raw):
    """A complete cumulative report also counts if the last event never arrives."""
    first = None
    result = (None, TokenDetail())
    try:
        for packet in bytes(raw).replace(b"\r\n", b"\n").split(b"\n\n")[:-1]:
            for event in frames(packet.decode() + "\n\n"):
                if event["type"] == "message_start":
                    if first is not None:
                        return None, TokenDetail()
                    first = event["message"]["usage"]
                if event["type"] == "message_delta":
                    if result[0] is not None:
                        return None, TokenDetail()
                    result = _usage(first, event["usage"])
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    return result


def decode(events, model, limit, can_call, emit):
    try:
        return _consume(events, model, limit, can_call, emit)
    except (KeyError, TypeError, AttributeError, IndexError, RecursionError):
        raise GatewayError("invalid_stream") from None


def _consume(events, model, limit, can_call, emit):
    initial = finish = block = call = None
    count = 0
    text = []
    done = False
    for event in events:
        kind = event["type"]
        _require(not done)
        if kind == "ping":
            continue
        if not initial:
            _require(kind == "message_start")
            msg = event["message"]
            _require(msg["model"] == model, "deployment_mismatch")
            _require(
                msg["type"] == "message"
                and msg["role"] == "assistant"
                and msg["content"] == []
                and not msg.get("stop_reason")
            )
            initial = msg["usage"]
            _require(isinstance(initial, dict) and initial, "invalid_usage")
        elif finish is not None:
            _require(kind == "message_stop")
            done = True
        elif kind == "message_delta":
            _require(count and not block)
            total, detail = _usage(initial, event["usage"])
            finish = event["delta"]["stop_reason"]
            _require(finish != "max_tokens" and detail.completion_tokens < limit, "truncated")
            _require(finish == ("tool_use" if call else "end_turn"), "invalid_finish")
        elif not block:
            _require(
                kind == "content_block_start"
                and type(event["index"]) is int
                and event["index"] == count
            )
            part = event["content_block"]
            block = part["type"]
            if block == "text":
                _require(part["text"] == "")
            else:
                _require(block == "tool_use" and can_call and not call, "unexpected_tool_call")
                _require(
                    part["input"] == {}
                    and all(isinstance(part[k], str) and part[k].strip() for k in ("id", "name")),
                    "invalid_tool_call",
                )
                call = {"id": part["id"], "name": part["name"], "arguments": ""}
        else:
            _require(type(event["index"]) is int and event["index"] == count)
            if kind == "content_block_stop":
                if block == "tool_use":
                    call["arguments"] = call["arguments"] or "{}"
                    _object(call["arguments"])
                block = None
                count += 1
                continue
            _require(kind == "content_block_delta")
            delta = event["delta"]
            if block == "text":
                _require(delta["type"] == "text_delta" and isinstance(delta["text"], str))
                text.append(delta["text"])
                if emit and text[-1]:
                    emit(text[-1])
            else:
                _require(
                    delta["type"] == "input_json_delta" and isinstance(delta["partial_json"], str)
                )
                call["arguments"] += delta["partial_json"]
    _require(done and not block, "incomplete_stream")
    answer = "".join(text)
    _require(call or answer.strip(), "text_required")
    return Completion(answer, call, total, "tool_calls" if call else "stop", detail)
