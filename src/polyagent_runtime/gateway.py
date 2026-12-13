"""One text choice from a configured Chat Completions endpoint."""

import json
from collections.abc import Iterator
from ipaddress import ip_address
from time import monotonic

import httpx


class GatewayError(ValueError):
    """A stable failure code safe to record without the prompt or upstream error."""


_MAX_BYTES = 8 << 20
_TIMEOUT = httpx.Timeout(30, connect=5)
_DEADLINE_SECONDS = 60


def _loopback(host: str) -> bool:
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def _endpoint(base_url: str) -> httpx.URL:
    if not isinstance(base_url, str):
        raise GatewayError("invalid_gateway_url")
    try:
        url = httpx.URL(base_url)
    except (httpx.InvalidURL, TypeError, ValueError):
        raise GatewayError("invalid_gateway_url") from None
    if (
        not url.host
        or url.userinfo
        or (url.port is not None and not 0 < url.port <= 65535)
        or "?" in base_url
        or "#" in base_url
        or not url.path.endswith("/v1")
        or not (url.scheme == "https" or (url.scheme == "http" and _loopback(url.host)))
    ):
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
    for line in body.split("\n"):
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


def _text(choice: dict) -> str:
    if type(choice.get("index")) is not int or choice["index"] != 0:
        raise GatewayError("invalid_choice")
    delta = choice.get("delta")
    if not isinstance(delta, dict) or delta.get("role", "assistant") != "assistant":
        raise GatewayError("invalid_delta")
    if (
        "tool_calls" in choice
        or "function_call" in choice
        or delta.get("tool_calls") not in (None, [])
        or delta.get("function_call") is not None
    ):
        raise GatewayError("tools_unsupported")
    if delta.get("audio") is not None or delta.get("refusal") is not None:
        raise GatewayError("text_required")
    if choice.get("finish_reason") not in (None, "stop"):
        raise GatewayError("incomplete_choice")
    content = delta.get("content")
    if content is not None and not isinstance(content, str):
        raise GatewayError("text_required")
    if content and ("\x00" in content or any("\ud800" <= c <= "\udfff" for c in content)):
        raise GatewayError("invalid_text")
    return content or ""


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


def _completion(body: str) -> tuple[str, int | None]:
    parts = []
    stopped = reported = done = False
    usage = None
    stream_id = None
    events = _events(body)
    for payload in events:
        if done:
            raise GatewayError("after_done")
        if payload == "[DONE]":
            done = True
            continue
        chunk = _object(payload)
        if "tool_calls" in chunk or "function_call" in chunk:
            raise GatewayError("tools_unsupported")
        choices = chunk.get("choices")
        if reported or not isinstance(choices, list):
            raise GatewayError("invalid_stream")
        if not choices and "polyagent" not in chunk and "usage" not in chunk:
            if not stopped or usage is not None:
                raise GatewayError("invalid_stream")
            chunk = _proxy_usage(chunk, events, stream_id)
            reported = True
        if chunk.get("id") is not None:
            if not isinstance(chunk["id"], str) or stream_id not in (None, chunk["id"]):
                raise GatewayError("invalid_stream_id")
            stream_id = chunk["id"]
        if choices:
            if stopped or len(choices) != 1 or not isinstance(choices[0], dict):
                raise GatewayError("invalid_choice")
            parts.append(_text(choices[0]))
            stopped = choices[0].get("finish_reason") == "stop"
        elif not stopped:
            raise GatewayError("invalid_stream")

        if "polyagent" in chunk:
            if choices or not isinstance(chunk["polyagent"], dict):
                raise GatewayError("invalid_report")
            reported = True
        if chunk.get("usage") is not None:
            if usage is not None or not stopped or not isinstance(chunk["usage"], dict):
                raise GatewayError("invalid_usage")
            usage = chunk["usage"]
            total = usage.get("total_tokens")
            if total is not None and (type(total) is not int or total < 0):
                raise GatewayError("invalid_usage")

    if not done or not stopped:
        raise GatewayError("incomplete_stream")
    text = "".join(parts)
    if not text.strip():
        raise GatewayError("text_required")
    return text, usage.get("total_tokens") if usage else None


class Gateway:
    """The server selects the endpoint and model. No retries, tools or fallback."""

    def __init__(
        self,
        base_url: str,
        model: str,
        api_key: str | None,
        *,
        loopback_only: bool = False,
        transport: httpx.BaseTransport | None = None,
    ):
        self._url = _endpoint(base_url)
        direct = self._url.host in ("127.0.0.1", "::1")
        if loopback_only and not direct:
            raise GatewayError("invalid_gateway_url")
        if not isinstance(model, str) or not model.strip():
            raise GatewayError("invalid_model")
        if api_key is None:
            if not direct:
                raise GatewayError("invalid_api_key")
        elif (
            not isinstance(api_key, str) or not api_key or not all("!" <= c <= "~" for c in api_key)
        ):
            raise GatewayError("invalid_api_key")
        self.model = model
        self._key = api_key
        self._transport = transport

    def _request(self, path: str, body: bytes | None = None) -> str:
        headers = {} if self._key is None else {"Authorization": f"Bearer {self._key}"}
        if body is not None:
            headers.update({"Content-Type": "application/json", "Accept": "text/event-stream"})
        deadline = monotonic() + _DEADLINE_SECONDS
        try:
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
                    if response.status_code != 200:
                        raise GatewayError(f"http_{response.status_code}")
                    media = response.headers.get("content-type", "").split(";")[0].strip().lower()
                    if body is not None and media != "text/event-stream":
                        raise GatewayError("stream_required")
                    result = bytearray()
                    for block in response.iter_bytes():
                        if monotonic() > deadline:
                            raise GatewayError("timeout")
                        if len(result) + len(block) > _MAX_BYTES:
                            raise GatewayError("response_too_large")
                        result.extend(block)
                    return result.decode("utf-8")
        except httpx.TimeoutException:
            raise GatewayError("timeout") from None
        except (httpx.HTTPError, httpx.InvalidURL, OSError, UnicodeError):
            raise GatewayError("transport_error") from None

    def check(self) -> None:
        """Verify the configured alias is listed. This does not probe the engine."""
        models = _object(self._request("models")).get("data")
        if not isinstance(models, list) or not all(isinstance(m, dict) for m in models):
            raise GatewayError("invalid_models")
        if not any(m.get("id") == self.model for m in models):
            raise GatewayError("model_unavailable")

    def complete(self, messages: list[dict], *, max_tokens: int) -> tuple[str, int | None]:
        """Return only completed text and the reported total, if supplied."""
        if type(max_tokens) is not int or max_tokens <= 0:
            raise GatewayError("invalid_max_tokens")
        if not isinstance(messages, list) or not messages:
            raise GatewayError("invalid_messages")
        for message in messages:
            if (
                not isinstance(message, dict)
                or message.keys() != {"role", "content"}
                or message["role"] not in ("system", "developer", "user", "assistant")
                or not isinstance(message["content"], str)
            ):
                raise GatewayError("text_messages_only")
        request = {
            "messages": messages,
            "model": self.model,
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_tokens": max_tokens,
        }
        try:
            body = json.dumps(request, ensure_ascii=False, separators=(",", ":")).encode()
        except ValueError:
            raise GatewayError("invalid_request") from None
        if len(body) > _MAX_BYTES:
            raise GatewayError("request_too_large")
        return _completion(self._request("chat/completions", body))
