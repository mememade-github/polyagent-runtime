"""Text or one strict tool call through a keyed Chat Completions or Messages gateway."""

import asyncio
import json
import os
import re
import stat
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from hashlib import sha256
from ipaddress import ip_address
from time import monotonic
from typing import NamedTuple

import httpx


class TokenDetail(NamedTuple):
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    invalid: bool = False


def _detail(usage: dict) -> TokenDetail:
    """Keep a valid total independent of any optional, untrusted breakdown."""
    prompt = usage.get("prompt_tokens")
    output = usage.get("completion_tokens")
    total = usage.get("total_tokens")
    details = usage.get("prompt_tokens_details")
    if details is not None and not isinstance(details, dict):
        return TokenDetail(invalid=True)
    cached = (details or {}).get("cached_tokens")
    if any(n is not None and (type(n) is not int or n < 0) for n in (prompt, cached)):
        return TokenDetail(invalid=True)
    if cached is not None and prompt is not None and cached > prompt:
        return TokenDetail(invalid=True)
    if total is not None:
        # Even when prompt is missing, its cached subset is a lower bound.
        minimum = (prompt if prompt is not None else cached or 0) + (output or 0)
        if minimum > total or (prompt is not None and output is not None and minimum != total):
            return TokenDetail(invalid=True)
    return TokenDetail(prompt, output, cached)


class GatewayError(ValueError):
    """A stable failure code safe to record without the prompt or upstream error."""

    def __init__(
        self,
        code: str,
        usage: int | None = None,
        detail: TokenDetail | None = None,
        response_id_sha256: str | None = None,
    ):
        super().__init__(code)
        self.usage = usage
        self.detail = detail or TokenDetail()
        self.response_id_sha256 = response_id_sha256


class Overload(GatewayError):
    """A bounded, deployment-specific proxy refusal before any stream."""


class Completion(NamedTuple):
    text: str
    call: dict | None
    usage_total: int | None
    finish_reason: str
    detail: TokenDetail = TokenDetail()
    response_id_sha256: str | None = None


_MAX_BYTES = 8 << 20
_TIMEOUT = httpx.Timeout(30, connect=5)
_DEADLINE_SECONDS = 60


def _internal(host: str) -> bool:
    """A loopback address or a single-label service name on an internal network."""
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return re.fullmatch(r"[a-z]([a-z0-9-]{0,61}[a-z0-9])?", host) is not None


def _service_url(value: str) -> httpx.URL | None:
    """https, or http only to a loopback address or a single-label host name.
    No credentials, query or fragment. Also applied to the trace endpoint."""
    if not isinstance(value, str):
        return None
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, TypeError, ValueError):
        return None
    if (
        not url.host
        or url.userinfo
        or (url.port is not None and not 0 < url.port <= 65535)
        or "?" in value
        or "#" in value
        or not (url.scheme == "https" or (url.scheme == "http" and _internal(url.host)))
    ):
        return None
    return url


def _endpoint(base_url: str) -> httpx.URL:
    url = _service_url(base_url)
    if url is None or not url.path.endswith("/v1"):
        raise GatewayError("invalid_gateway_url")
    return url


def _unique_object(pairs: list[tuple]) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise GatewayError("duplicate_field")
    return value


def _reject_constant(_: str) -> None:
    raise GatewayError("invalid_json")


def _object(payload: str) -> dict:
    try:
        value = json.loads(
            payload, object_pairs_hook=_unique_object, parse_constant=_reject_constant
        )
    except GatewayError:
        raise
    except (ValueError, RecursionError):
        raise GatewayError("invalid_json") from None
    if not isinstance(value, dict):
        raise GatewayError("invalid_response")
    if "error" in value:
        raise GatewayError("provider_error")
    return value


def _events(body: str) -> Iterator[str]:
    """Require a complete SSE event, even for the terminal marker."""
    body = body.replace("\r\n", "\n")
    data = []
    # The field after the last newline has no terminator. It cannot close an event.
    for line in body.split("\n")[:-1]:
        if line.startswith(":") or line == "event: message":
            continue
        if line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif line.startswith("event:"):
            raise GatewayError("provider_error")
        elif line:
            raise GatewayError("invalid_stream")
        elif data:
            yield "\n".join(data)
            data.clear()
    if data or not body.endswith("\n\n"):
        raise GatewayError("incomplete_stream")


def _call_part(part, call: dict | None) -> dict:
    """Accumulate tool call 0. A proxy may repeat id, type and name as null, and
    LiteLLM 1.113.3 repeats `type: function` on every continuation chunk."""
    if not isinstance(part, dict) or not part.keys() <= {"index", "id", "type", "function"}:
        raise GatewayError("invalid_tool_call")
    if type(part.get("index")) is not int:
        raise GatewayError("invalid_tool_call")
    if part["index"] != 0:
        raise GatewayError("parallel_calls")
    function = part.get("function")
    if function is None:
        function = {}
    if not isinstance(function, dict) or not function.keys() <= {"name", "arguments"}:
        raise GatewayError("invalid_tool_call")
    call = call or {"id": None, "type": None, "name": None, "arguments": ""}
    for key, value in zip(
        ("id", "type", "name"), (part.get("id"), part.get("type"), function.get("name"))
    ):
        if value is not None:
            repeated = key == "type" and call[key] == value
            if not isinstance(value, str) or (call[key] is not None and not repeated):
                raise GatewayError("invalid_tool_call")
            call[key] = value
    fragment = function.get("arguments")
    if fragment is not None:
        if not isinstance(fragment, str):
            raise GatewayError("invalid_tool_call")
        call["arguments"] += fragment
    return call


def _delta(choice: dict, call: dict | None, tools: bool) -> tuple[str, dict | None]:
    if type(choice.get("index")) is not int or choice["index"] != 0:
        raise GatewayError("invalid_choice")
    delta = choice.get("delta")
    if not isinstance(delta, dict) or delta.get("role", "assistant") != "assistant":
        raise GatewayError("invalid_delta")
    if "function_call" in choice or delta.get("function_call") is not None:
        raise GatewayError("legacy_function_call" if tools else "tools_unsupported")
    parts = delta.get("tool_calls")
    if "tool_calls" in choice or parts not in (None, []):
        if not tools:
            raise GatewayError("tools_unsupported")
        if not isinstance(parts, list) or "tool_calls" in choice:
            raise GatewayError("invalid_tool_call")
        for part in parts:
            call = _call_part(part, call)
    if delta.get("audio") is not None or delta.get("refusal") is not None:
        raise GatewayError("text_required")
    if choice.get("finish_reason") == "length":
        raise GatewayError("truncated")
    if choice.get("finish_reason") not in (None, "stop", *(("tool_calls",) if tools else ())):
        raise GatewayError("incomplete_choice")
    content = delta.get("content")
    if content is not None and not isinstance(content, str):
        raise GatewayError("text_required")
    if content and ("\x00" in content or any("\ud800" <= c <= "\udfff" for c in content)):
        raise GatewayError("invalid_text")
    return content or "", call


def _proxy_usage(report: dict, events: Iterator[str], stream_id: str | None) -> dict:
    """LiteLLM can strip the polyagent field just before its final usage chunk."""
    if (
        not stream_id
        or report.keys() != {"id", "created", "model", "object", "choices"}
        or report["id"] != stream_id
        or report["object"] != "chat.completion.chunk"
        or type(report["created"]) is not int
        or not isinstance(report["model"], str)
    ):
        raise GatewayError("invalid_report")
    chunk = _object(next(events, ""))
    if (
        chunk.keys() != report.keys() | {"usage"}
        or any(chunk[k] != report[k] for k in ("id", "model", "object", "choices"))
        or type(chunk["created"]) is not int
        or not isinstance(chunk["usage"], dict)
        or chunk["usage"].get("total_tokens") is None
    ):
        raise GatewayError("invalid_usage")
    return chunk


def _completion(body: str, *, tools: bool, max_tokens: int) -> Completion:
    seen = {}
    try:
        return _accumulate(body, tools, max_tokens, seen)
    except GatewayError as exc:
        exc.usage = seen.get("total")
        exc.detail = seen.get("detail", TokenDetail())
        exc.response_id_sha256 = seen.get("response_id_sha256")
        raise


def _accumulate(
    body: str | Iterator[str], tools: bool, max_tokens: int | None, seen: dict, on_text=None
) -> Completion:
    parts = []
    stopped = reported = done = False
    usage = call = finish = rejected = None
    stream_id = None
    missing_id = False
    events = _events(body) if isinstance(body, str) else body
    for payload in events:
        if done:
            raise GatewayError("after_done")
        if payload == "[DONE]":
            done = True
            continue
        chunk = _object(payload)
        if "tool_calls" in chunk or "function_call" in chunk:
            raise GatewayError("invalid_tool_call" if tools else "tools_unsupported")
        choices = chunk.get("choices")
        if reported or not isinstance(choices, list):
            raise GatewayError("invalid_stream")
        if not choices and "polyagent" not in chunk and "usage" not in chunk:
            if not stopped or usage is not None:
                raise GatewayError("invalid_stream")
            chunk = _proxy_usage(chunk, events, stream_id)
            reported = True
        if chunk.get("id") is None:
            missing_id = True
        else:
            if not isinstance(chunk["id"], str) or stream_id not in (None, chunk["id"]):
                raise GatewayError("invalid_stream_id")
            stream_id = chunk["id"]
        if choices:
            if stopped or len(choices) != 1 or not isinstance(choices[0], dict):
                raise GatewayError("invalid_choice")
            # A rejected choice can still have a metering record in this or a later event.
            if rejected is None:
                try:
                    text, call = _delta(choices[0], call, tools)
                    parts.append(text)
                except GatewayError as exc:
                    rejected = exc
                else:
                    if text and call is None and on_text:
                        on_text(text)
            finish = choices[0].get("finish_reason")
            stopped = finish is not None
        elif not stopped:
            raise GatewayError("invalid_stream")

        if "polyagent" in chunk:
            if choices or not isinstance(chunk["polyagent"], dict):
                raise GatewayError("invalid_report")
            reported = True
        if chunk.get("usage") is not None:
            if usage is not None or not stopped or not isinstance(chunk["usage"], dict):
                seen.clear()
                raise GatewayError("invalid_usage")
            usage = chunk["usage"]
            for field in ("total_tokens", "completion_tokens"):
                count = usage.get(field)
                if count is not None and (type(count) is not int or count < 0):
                    raise GatewayError("invalid_usage")
            seen["total"] = usage.get("total_tokens")
            seen["detail"] = _detail(usage)

    response_id = None if missing_id else _response_id_sha256(stream_id)
    if rejected is not None:
        if done and stopped and str(rejected) == "truncated":
            seen["response_id_sha256"] = response_id
        raise rejected
    if not done or not stopped:
        raise GatewayError("incomplete_stream")
    # An engine can close a call cut at the token limit as a complete-looking object.
    if max_tokens is not None and usage and (usage.get("completion_tokens") or 0) >= max_tokens:
        seen["response_id_sha256"] = response_id
        raise GatewayError("truncated")
    if call is not None:
        if call["id"] is None or call["name"] is None or call["type"] != "function":
            raise GatewayError("invalid_tool_call")
        call = {"id": call["id"], "name": call["name"], "arguments": call["arguments"]}
    elif finish == "tool_calls":
        raise GatewayError("invalid_tool_call")
    text = "".join(parts)
    if call is None and not text.strip():
        raise GatewayError("text_required")
    seen["response_id_sha256"] = response_id
    return Completion(
        text, call, seen.get("total"), finish, seen.get("detail", TokenDetail()), response_id
    )


def _live_events(blocks: Iterator[bytes], received: bytearray, parser=_events) -> Iterator:
    """Keep complete SSE frames across arbitrary HTTP, CRLF and UTF-8 boundaries."""
    start = scan = 0
    separator = re.compile(rb"\r?\n\r?\n")
    for block in blocks:
        received.extend(block)
        while match := separator.search(received, scan):
            end = match.end()
            yield from parser(received[start:end].decode("utf-8"))
            start = scan = end
        scan = max(start, len(received) - 3)
    if start != len(received) or not received:
        raise GatewayError("incomplete_stream")


def _received_usage(data: bytearray) -> tuple[int | None, TokenDetail]:
    """Keep a validated usage event even if the transport subsequently fails."""
    if not data:
        return None, TokenDetail()
    try:
        prefix = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        prefix = data[: exc.start].decode("utf-8")
    seen = {}
    try:
        _accumulate(prefix, tools=True, max_tokens=None, seen=seen)
    except GatewayError:
        # The request still fails. Only metering from complete events survives.
        pass
    return seen.get("total"), seen.get("detail", TokenDetail())


def _overload(response, expected, deadline):
    code = response.status_code
    if (
        not expected
        or code not in (429, 503)
        or response.headers.get_list("x-litellm-model-id") != [expected["x-litellm-model-id"]]
        or any(response.headers.get_list(k) not in ([], [v]) for k, v in expected.items())
        or response.headers.get("content-type", "").split(";")[0].lower().strip()
        != "application/json"
    ):
        return False
    raw = bytearray()
    for block in response.iter_bytes():
        if len(raw) + len(block) > 8192 or monotonic() > deadline:
            return False
        raw.extend(block)
    try:
        body = json.loads(
            raw.decode(), object_pairs_hook=_unique_object, parse_constant=_reject_constant
        )
    except (ValueError, RecursionError):
        return False
    if not isinstance(body, dict) or body.keys() != {"error"}:
        return False
    error = body["error"]
    return (
        isinstance(error, dict)
        and error.keys() <= {"message", "code", "type", "param"}
        and error.get("param") is None
        and isinstance(error.get("message"), str)
        and error.get("code") in (code, str(code))
        and error.get("type") == ("throttling_error" if code == 429 else "internal_server_error")
    )


def _bad_request(response: httpx.Response) -> str:
    """Name a refused strict field or a refused `parallel_tool_calls: false`.
    Never record or log the body."""
    data = bytearray()
    for block in response.iter_bytes():
        data.extend(block[: 8192 - len(data)])
        if len(data) >= 8192:
            break
    try:
        error = json.loads(data.decode("utf-8"))["error"]
        param, message = error.get("param"), error.get("message")
    except (ValueError, RecursionError, KeyError, TypeError, AttributeError):
        return "http_400"
    if (isinstance(param, str) and param.endswith(".function.strict")) or (
        isinstance(message, str) and re.search(r"tools\[\d+\]\.function\.strict", message)
    ):
        return "strict_unsupported"
    # The runtime always sends false, so a refusal naming the field refuses that value.
    if param == "parallel_tool_calls" or (
        isinstance(message, str) and re.search(r"\bparallel_tool_calls\b", message)
    ):
        return "parallel_tool_calls_unsupported"
    return "http_400"


def _wire_call(call) -> bool:
    return (
        isinstance(call, dict)
        and call.keys() == {"id", "type", "function"}
        and isinstance(call["id"], str)
        and call["type"] == "function"
        and isinstance(call["function"], dict)
        and call["function"].keys() == {"name", "arguments"}
        and all(isinstance(v, str) for v in call["function"].values())
    )


def _message(message, tools: bool) -> bool:
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        return False
    role = message.get("role")
    if role in ("system", "developer", "user"):
        return message.keys() == {"role", "content"}
    if role == "assistant":
        calls = message.get("tool_calls")
        return message.keys() == {"role", "content"} or (
            tools
            and message.keys() == {"role", "content", "tool_calls"}
            and isinstance(calls, list)
            and calls
            and all(_wire_call(c) for c in calls)
        )
    # No name: the inference service rejects it on tool messages.
    return (
        tools
        and role == "tool"
        and message.keys() == {"role", "content", "tool_call_id"}
        and isinstance(message["tool_call_id"], str)
    )


_CACHE_PARTITION_HEADER = "llm_provider-x-polyagent-cache-partition"
_CACHE_PARTITION_APPLIED = "applied"
_RESPONSE_ID = re.compile(r"chatcmpl-[A-Za-z0-9][A-Za-z0-9_-]{0,118}", re.ASCII)
_SECRET_ID = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:sk-|gh[pousr]_|github_pat_)[A-Za-z0-9_-]{20,}",
    re.IGNORECASE,
)


def _hex64(value) -> bool:
    return type(value) is str and re.fullmatch(r"[0-9a-f]{64}", value, re.ASCII) is not None


def _response_id_sha256(value: str | None) -> str | None:
    """Hash a bounded Chat Completions response identifier, or drop unusable values."""
    if (
        type(value) is not str
        or _RESPONSE_ID.fullmatch(value) is None
        or _SECRET_ID.search(value) is not None
    ):
        return None
    return sha256(value.encode("ascii")).hexdigest()


def _chat_upstream(value) -> str:
    if type(value) is not str:
        raise GatewayError("invalid_deployment")
    try:
        normalized = str(_endpoint(value))
    except GatewayError:
        raise GatewayError("invalid_deployment") from None
    if normalized != value:
        raise GatewayError("invalid_deployment")
    return value


def _messages_origin(value):
    url = _service_url(value)
    if not url or str(url) != value or url.path != "/" or value.endswith("/"):
        raise GatewayError("invalid_gateway_url")
    return value


def _bearer(value):
    if not isinstance(value, str) or not value or not all("!" <= c <= "~" for c in value):
        raise GatewayError("invalid_api_key")
    return value


def _read_key(path):
    # The issuer atomically replaces a single file on a trusted read-only mount.
    try:
        with open(
            path, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)
        ) as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o037:
                raise GatewayError("invalid_api_key")
            data = stream.read(8193)
            if len(data) <= 8192:
                return _bearer(data.decode("ascii").removesuffix("\n"))
    except (OSError, ValueError):
        pass
    raise GatewayError("invalid_api_key")


class Gateway:
    """The server selects the keyed endpoint and model. No retries or fallback."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None,
        *,
        key_file: str | None = None,
        transport: httpx.BaseTransport | None = None,
        wire: str = "chat",
        alternate: "Gateway | None" = None,
        auto_zero_deployment: str | None = None,
        cache_partition_deployment: str | None = None,
    ):
        if wire not in ("chat", "messages"):
            raise GatewayError("invalid_gateway_wire")
        self.wire = wire
        if auto_zero_deployment is not None and (
            not isinstance(auto_zero_deployment, str)
            or not re.fullmatch("[0-9a-f]{64}", auto_zero_deployment)
        ):
            raise GatewayError("invalid_deployment")
        self._auto_zero_deployment = auto_zero_deployment
        if cache_partition_deployment is not None and (
            wire != "chat" or not _hex64(cache_partition_deployment)
        ):
            raise GatewayError("invalid_deployment")
        self._cache_partition_deployment = cache_partition_deployment
        self.alternate = alternate
        self._url = _endpoint(base_url)
        if not isinstance(model, str) or not model.strip():
            raise GatewayError("invalid_model")
        if key_file is not None and (api_key is not None or not os.path.isabs(key_file)):
            raise GatewayError("invalid_api_key")
        self.model = model
        self._key_file = key_file
        self._key = _bearer(api_key) if key_file is None else None
        self._transport = transport

    @property
    def destination(self):
        """Non-secret routing configuration. Credentials stay with the gateway."""
        return {
            "url": str(self._url),
            "model": self.model,
            **({"wire": "messages"} if self.wire == "messages" else {}),
        }

    @property
    def cache_partition_deployment(self) -> str | None:
        """Pinned chat deployment ID when dedicated cache partitioning is configured."""
        return self._cache_partition_deployment

    def sampling_temperature(
        self,
        *,
        tools: list[dict] | None = None,
        tool_choice: str | None = None,
        deployment: str | None = None,
        alternate: bool = False,
    ) -> float | None:
        """Single source for applying temperature=0.0 on the selected chat deployment."""
        if (
            not alternate
            and self.wire == "chat"
            and tools
            and tool_choice == "auto"
            and deployment is not None
            and deployment == self._auto_zero_deployment
        ):
            return 0.0
        return None

    async def _metadata(self, path, headers):
        # An inactivity timeout alone permits a peer to drip headers forever
        # while a policy replacement is waiting for this probe to finish.
        result = bytearray()
        async with (
            asyncio.timeout(10),
            httpx.AsyncClient(
                base_url=self._url,
                headers=headers,
                timeout=_TIMEOUT,
                trust_env=False,
                follow_redirects=False,
            ) as client,
            client.stream("GET", path) as response,
        ):
            if response.status_code != 200:
                raise GatewayError(f"http_{response.status_code}")
            async for part in response.aiter_bytes():
                if len(result) + len(part) > _MAX_BYTES:
                    raise GatewayError("response_too_large")
                result.extend(part)
        return result.decode("utf-8")

    def _request(
        self,
        path: str,
        body: bytes | None = None,
        *,
        auth: bool = True,
        expected: dict | None = None,
        success_expected: dict | None = None,
        on_text: Callable[[str], None] | None = None,
        max_tokens: int | None = None,
        can_call: bool = False,
    ) -> str | Completion:
        headers = {}
        if auth:
            key = _read_key(self._key_file) if self._key_file else self._key
            headers["Authorization"] = f"Bearer {key}"
        if path == "messages":
            from . import messages as native

            headers["anthropic-version"] = "2023-06-01"
        if body is not None:
            headers.update({"Content-Type": "application/json", "Accept": "text/event-stream"})
        deadline = monotonic() + _DEADLINE_SECONDS
        result = bytearray()
        seen = {}
        try:
            if body is None and self._transport is None:
                return asyncio.run(self._metadata(path, headers))
            with httpx.Client(
                base_url=self._url,
                headers=headers,
                timeout=_TIMEOUT,
                trust_env=False,
                follow_redirects=False,
                transport=self._transport,
            ) as client:
                method = "GET" if body is None else "POST"
                with client.stream(method, path, content=body) as response:
                    if response.status_code == 400 and body is not None:
                        raise GatewayError(_bad_request(response))
                    if response.status_code != 200:
                        if body is not None and _overload(response, expected, deadline):
                            raise Overload(f"http_{response.status_code}")
                        raise GatewayError(f"http_{response.status_code}")
                    media = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    if body is not None and media != "text/event-stream":
                        raise GatewayError("stream_required")

                    def blocks():
                        for block in response.iter_bytes():
                            if monotonic() > deadline:
                                raise GatewayError("timeout")
                            if len(result) + len(block) > _MAX_BYTES:
                                raise GatewayError("response_too_large")
                            yield block

                    checked = (
                        {**(expected or {}), **success_expected} if success_expected else expected
                    )
                    mismatch = checked and any(
                        response.headers.get_list(key) != [value] for key, value in checked.items()
                    )
                    if path == "messages" and not mismatch:
                        stream = blocks()
                        try:
                            return native.decode(
                                _live_events(stream, result, native.frames),
                                expected["x-litellm-model-id"],
                                max_tokens,
                                can_call,
                                on_text,
                            )
                        except GatewayError:
                            # No further text delivery after rejection. Continue
                            # the bounded read for any final usage report.
                            for block in stream:
                                result.extend(block)
                            raise
                    if on_text and not mismatch:
                        return _accumulate(
                            _live_events(blocks(), result), False, max_tokens, seen, on_text
                        )
                    for block in blocks():
                        result.extend(block)
                    if mismatch:
                        # The request may already have been processed. Preserve usage,
                        # discard the response and never try a different deployment.
                        raise GatewayError("deployment_mismatch")
                    return result.decode("utf-8")
        except Overload:
            raise
        except GatewayError as exc:
            code = str(exc)
        except (httpx.TimeoutException, TimeoutError):
            code = "timeout"
        except (httpx.HTTPError, httpx.InvalidURL, OSError, UnicodeError):
            code = "transport_error"
        if body is not None:
            usage, detail = (
                native.received(result) if path == "messages" else _received_usage(result)
            )
            response_id = (
                seen.get("response_id_sha256")
                if path != "messages" and code == "truncated"
                else None
            )
            raise GatewayError(code, usage, detail, response_id)
        raise GatewayError(code)

    def check(self, *, guard=nullcontext) -> dict | None:
        """Verify the alias is listed and that the endpoint refuses a request without the key.

        An inference server has no authentication, so a direct address fails here.
        When pinned to a cache-partition deployment, also verify the single static deployment ID.
        This does not probe the engine.
        """
        try:
            with guard():
                self._request("models", auth=False)
        except GatewayError as exc:
            if not str(exc).startswith("http_"):
                raise
            if str(exc) != "http_401":
                raise GatewayError("gateway_unauthenticated") from None
        else:
            raise GatewayError("gateway_unauthenticated")
        with guard():
            models = _object(self._request("models")).get("data")
        if not isinstance(models, list) or not all(isinstance(m, dict) for m in models):
            raise GatewayError("invalid_models")
        if not any(m.get("id") == self.model for m in models):
            raise GatewayError("model_unavailable")
        if self._cache_partition_deployment is not None:
            with guard():
                return self.deployment()
        return None

    def deployment(self):
        """Read the single static LiteLLM deployment, without forwarding input."""
        data = _object(self._request("model/info")).get("data")
        if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], dict):
            raise GatewayError("invalid_deployment")
        row = data[0]
        params = row.get("litellm_params")
        info = row.get("model_info")
        if (
            row.get("model_name") != self.model
            or not isinstance(params, dict)
            or not isinstance(info, dict)
            or info.get("db_model") is not False
            or params.get("custom_llm_provider")
            != ("anthropic" if self.wire == "messages" else "openai")
            or params.get("num_retries") != 0
            or not isinstance(info.get("id"), str)
            or not re.fullmatch("[0-9a-f]{64}", info["id"])
            or not isinstance(params.get("model"), str)
            or not params["model"].strip()
            or not isinstance(params.get("api_base"), str)
        ):
            raise GatewayError("invalid_deployment")
        if (
            self._cache_partition_deployment is not None
            and info["id"] != self._cache_partition_deployment
        ):
            raise GatewayError("deployment_mismatch")
        return {
            **self.destination,
            "deployment": info["id"],
            "upstream": _messages_origin(params["api_base"])
            if self.wire == "messages"
            else str(_endpoint(params["api_base"])),
            "profile": params["model"],
        }

    def complete(
        self,
        messages: list[dict],
        *,
        max_tokens: int,
        tools: list[dict] | None = None,
        tool_choice: str | None = None,
        deployment: str | None = None,
        upstream: str | None = None,
        frame: tuple[dict, bytes] | None = None,
        on_text: Callable[[str], None] | None = None,
        alternate: bool = False,
        cache_partition: str | None = None,
    ) -> Completion:
        """Return completed text, at most one tool call and the reported total, if supplied."""
        if type(max_tokens) is not int or max_tokens <= 0:
            raise GatewayError("invalid_max_tokens")
        if not isinstance(messages, list) or not messages:
            raise GatewayError("invalid_messages")
        if not all(_message(m, tools is not None) for m in messages):
            raise GatewayError("invalid_messages")
        if self.wire == "messages" and (not deployment or not upstream or frame is not None):
            raise GatewayError("invalid_deployment")
        if frame is not None:
            from .vision import png_url

            if (
                not deployment
                or not upstream
                or tools is not None
                or len(messages) != 1
                or messages[0]["role"] != "user"
            ):
                raise GatewayError("invalid_frame")
            try:
                url = png_url(*frame)
            except (ValueError, KeyError, TypeError):
                raise GatewayError("invalid_frame") from None
            messages = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": messages[0]["content"]},
                        {"type": "image_url", "image_url": {"url": url}},
                    ],
                }
            ]
        request = {
            "messages": messages,
            "model": deployment if deployment is not None else self.model,
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_tokens": max_tokens,
        }
        required_name = None
        if tools is not None:
            # Every definition is strict. There is no switch and no retry without it.
            if not isinstance(tools, list) or not tools:
                raise GatewayError("invalid_tools")
            for definition in tools:
                if (
                    not isinstance(definition, dict)
                    or definition.get("type") != "function"
                    or not isinstance(definition.get("function"), dict)
                    or definition["function"].get("strict") is not True
                ):
                    raise GatewayError("strict_required")
            if tool_choice == "required":
                # The caller has selected the operation. Messages can only encode auto or none.
                required_name = tools[0]["function"].get("name")
                if self.wire != "chat" or len(tools) != 1:
                    raise GatewayError("invalid_tool_choice")
                if not isinstance(required_name, str) or not required_name.strip():
                    raise GatewayError("invalid_tools")
            elif tool_choice not in (None, "auto", "none"):
                raise GatewayError("invalid_tool_choice")
            request.update(tools=tools, parallel_tool_calls=False)
            if tool_choice is not None:
                request["tool_choice"] = tool_choice
            temperature = self.sampling_temperature(
                tools=tools, tool_choice=tool_choice, deployment=deployment, alternate=alternate
            )
            if temperature is not None:
                request["temperature"] = temperature
        elif tool_choice is not None:
            raise GatewayError("invalid_tool_choice")
        require_partition = False
        if self._cache_partition_deployment is not None:
            if alternate:
                raise GatewayError("cache_partition_unsupported")
            if not _hex64(deployment):
                raise GatewayError("invalid_deployment")
            if deployment != self._cache_partition_deployment:
                raise GatewayError("deployment_mismatch")
            _chat_upstream(upstream)
            if cache_partition is None:
                raise GatewayError("cache_partition_required")
            if not _hex64(cache_partition):
                raise GatewayError("invalid_cache_partition")
            request["polyagent"] = {"cache_partition": cache_partition}
            require_partition = True
        elif cache_partition is not None:
            raise GatewayError("cache_partition_unsupported")
        if self.wire == "messages":
            from .messages import encode

            request = encode(request)
        try:
            body = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()
        except ValueError:
            raise GatewayError("invalid_request") from None
        if len(body) > _MAX_BYTES:
            raise GatewayError("request_too_large")
        expected = None
        if deployment is not None or upstream is not None:
            if not deployment or not upstream:
                raise GatewayError("invalid_deployment")
            expected = {
                "x-litellm-model-id": deployment,
                "x-litellm-model-api-base": upstream,
                "x-litellm-attempted-retries": "0",
                "x-litellm-attempted-fallbacks": "0",
            }
        success_expected = (
            {_CACHE_PARTITION_HEADER: _CACHE_PARTITION_APPLIED} if require_partition else None
        )
        if on_text is not None and (
            not expected or frame is not None or (tools is not None and tool_choice != "none")
        ):
            raise GatewayError("invalid_partial_request")
        if self.wire == "messages":
            return self._request(
                "messages",
                body,
                expected=expected,
                on_text=on_text,
                max_tokens=max_tokens,
                can_call=bool(tools and tool_choice != "none"),
            )
        if on_text is not None:
            return self._request(
                "chat/completions",
                body,
                expected=expected,
                success_expected=success_expected,
                on_text=on_text,
                max_tokens=max_tokens,
            )
        stream = self._request(
            "chat/completions",
            body,
            expected=expected,
            success_expected=success_expected,
        )
        reply = _completion(stream, tools=tools is not None, max_tokens=max_tokens)
        if required_name is not None and (
            reply.call is None
            or reply.call["name"] != required_name
            or not reply.call["id"].strip()
        ):
            raise GatewayError(
                "invalid_tool_call", reply.usage_total, reply.detail, reply.response_id_sha256
            )
        return reply
