"""Opt-in metadata spans. Check the collector and current grants at delivery."""

import asyncio
import logging
import os
import re
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from uuid import UUID

import httpx
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult

from .authorization import TOOLS
from .gateway import _service_url

# Keep the provider private. Framework instrumentation can include document URLs.
_tracer = trace.NoOpTracer()
_claim = ContextVar("runtime_claim", default=None)
_log = logging.getLogger(__name__)
_SCHEMA_URL = "https://opentelemetry.io/schemas/1.40.0"
_REFERENCES = ("runtime.run_id", "gen_ai.conversation.id", "runtime.policy_version")
_VALUES = {
    "runtime.mode": {"demo", "local", "agent"},
    "gen_ai.operation.name": {"invoke_agent", "execute_tool", "chat"},
    "gen_ai.provider.name": {"polyagent_runtime", "litellm", "openai_compatible"},
    "error.type": {
        "GatewayError",
        "Overload",
        "StorageError",
        "LimitExceeded",
        "Unavailable",
        "PollInterrupted",
        "_OTHER",
    },
    "gen_ai.tool.name": TOOLS,
}


def _safe(span):
    if span.name not in (
        "invoke_agent",
        "execute_tool",
        "chat",
        "mcp.tasks.get",
        "mcp.tasks.update",
    ):
        return False
    if (
        span.events
        or span.links
        or span.dropped_attributes
        or span.dropped_events
        or span.dropped_links
    ):
        return False
    attrs = span.attributes
    if "runtime.claim_seq" not in attrs or "runtime.generation" not in attrs:
        return False
    if not span.name.startswith("mcp.") and attrs.get("gen_ai.operation.name") != span.name:
        return False
    if span.status.description or span.context.trace_state:
        return False
    for name, value in span.attributes.items():
        if name in _REFERENCES[:2] or name in (
            "gen_ai.tool.call.id",
            "runtime.approval_id",
            "runtime.plan_id",
        ):
            if str(UUID(value)) != value:
                return False
        elif name == "gen_ai.request.model":
            if span.name != "chat" or not re.fullmatch(r"[0-9a-f]{64}", value):
                return False
        elif name == "gen_ai.request.temperature":
            if span.name != "chat" or type(value) is not float or value != 0.0:
                return False
        elif name in (
            "runtime.claim_seq",
            "gen_ai.usage.input_tokens",
            "gen_ai.usage.output_tokens",
            "gen_ai.usage.cache_read.input_tokens",
            "runtime.policy_version",
            "runtime.generation",
            "runtime.attempts",
            "runtime.total_tokens",
        ):
            if type(value) is not int or value < 0:
                return False
        elif name in ("runtime.usage_partial", "runtime.deferred"):
            if type(value) is not bool:
                return False
        elif name == "gen_ai.response.finish_reasons":
            if not isinstance(value, tuple) or not set(value) <= {"stop", "tool_calls", "length"}:
                return False
        elif value not in _VALUES.get(name, ()):
            return False
    return True


async def _post(endpoint, body):
    # Bound the interval that a collector can hold up a policy change.
    async with (
        asyncio.timeout(2),
        httpx.AsyncClient(trust_env=False, follow_redirects=False) as client,
        client.stream(
            "POST",
            endpoint,
            content=body,
            headers={"Content-Type": "application/x-protobuf", "Accept-Encoding": "identity"},
        ) as reply,
    ):
        if reply.status_code != 200 or "content-encoding" in reply.headers:
            raise ValueError
        data = bytearray()
        async for part in reply.aiter_raw():
            if len(data) + len(part) > 4096:
                raise ValueError
            data.extend(part)
        partial = ExportTraceServiceResponse.FromString(bytes(data)).partial_success
        if partial.rejected_spans or partial.error_message:
            raise ValueError


class _Collector(SpanExporter):
    def __init__(self, store, endpoint):
        self.store = store
        self.endpoint = endpoint

    def export(self, spans):
        groups = defaultdict(list)
        failed = False
        for span in spans:
            try:
                if not _safe(span):
                    raise ValueError
                groups[tuple(span.attributes[k] for k in _REFERENCES)].append(span)
            except (KeyError, TypeError, ValueError, AttributeError):
                failed = True
                _log.warning("trace_invalid_metadata spans=1")
        for claim, records in groups.items():
            try:
                body = encode_spans(records).SerializeToString()
                with self.store.trace_delivery(*claim, self.endpoint) as allowed:
                    if not allowed:
                        failed = True
                        _log.warning("trace_denied spans=%d", len(records))
                        continue
                    # No SDK retry, redirect, proxy environment or deferred resend.
                    asyncio.run(_post(self.endpoint, body))
            except Exception:  # noqa: BLE001 - failures must not log an endpoint, body or DSN
                failed = True
                _log.warning("trace_delivery_failed spans=%d", len(records))
        return SpanExportResult.FAILURE if failed else SpanExportResult.SUCCESS


def configure_tracing(store=None) -> TracerProvider:
    global _tracer
    trace_mode = os.environ.get("RUNTIME_TRACE")
    endpoint = "http://127.0.0.1:4318/v1/traces"
    if trace_mode == "otlp":
        endpoint = os.environ.get("RUNTIME_OTLP_ENDPOINT", endpoint)
        if _service_url(endpoint) is None:
            raise ValueError("invalid_otlp_endpoint")
    provider = TracerProvider(resource=Resource({"service.name": "polyagent-runtime"}))
    if trace_mode in ("loopback", "otlp"):
        provider.add_span_processor(BatchSpanProcessor(_Collector(store, endpoint)))
    _tracer = provider.get_tracer("polyagent_runtime", schema_url=_SCHEMA_URL)
    return provider


def tool_span(approval, operation="execute_tool"):
    return span(
        operation,
        **{
            "gen_ai.tool.name": approval["call"]["name"],
            "gen_ai.tool.call.id": approval["call"]["id"],
            "runtime.approval_id": approval["id"],
        },
    )


@contextmanager
def span(operation: str, *, deferred=(), **fields):
    # Start a private trace for each claim. Nested SDK calls inherit its references.
    if not operation.startswith("mcp."):
        fields["gen_ai.operation.name"] = operation
    token = None
    if operation == "invoke_agent":
        token = _claim.set(
            {
                k: fields[k]
                for k in (
                    *_REFERENCES,
                    "runtime.generation",
                    "runtime.claim_seq",
                    "runtime.plan_id",
                )
                if k in fields
            }
        )
    try:
        with _tracer.start_as_current_span(
            operation,
            context=Context() if token else None,
            kind=trace.SpanKind.CLIENT
            if operation == "chat" or operation.startswith("mcp.")
            else trace.SpanKind.INTERNAL,
            attributes={**fields, **(_claim.get() or {})},
            record_exception=False,
            set_status_on_exception=False,
        ) as current:
            try:
                yield current
            except deferred:
                current.set_attribute("runtime.deferred", True)
                raise
            except Exception as exc:
                category = type(exc).__name__
                current.set_attribute(
                    "error.type", category if category in _VALUES["error.type"] else "_OTHER"
                )
                current.set_status(trace.StatusCode.ERROR)
                raise
    finally:
        if token:
            _claim.reset(token)
