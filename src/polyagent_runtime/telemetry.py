"""Opt-in, metadata-only spans. Never attach application exception strings."""

import os
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from .gateway import _service_url

# Keep the provider private. Framework instrumentation can include document URLs.
_tracer = trace.NoOpTracer()


def configure_tracing() -> TracerProvider:
    global _tracer
    provider = TracerProvider(resource=Resource({"service.name": "polyagent-runtime"}))
    trace_mode = os.environ.get("RUNTIME_TRACE")
    if trace_mode in ("loopback", "otlp"):
        import requests
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        session = requests.Session()
        session.trust_env = False
        session.max_redirects = 0
        endpoint = "http://127.0.0.1:4318/v1/traces"
        if trace_mode == "otlp":
            endpoint = os.environ.get("RUNTIME_OTLP_ENDPOINT", endpoint)
            # The rule of the model address. The value is never echoed: it may hold a secret.
            if _service_url(endpoint) is None:
                raise ValueError("invalid_otlp_endpoint")
        exporter = OTLPSpanExporter(
            endpoint=endpoint,
            timeout=2,
            session=session,
        )
        provider.add_span_processor(BatchSpanProcessor(exporter))
    _tracer = provider.get_tracer("polyagent_runtime")
    return provider


@contextmanager
def span(operation: str, **fields):
    with _tracer.start_as_current_span(
        operation, attributes=fields, record_exception=False, set_status_on_exception=False
    ) as current:
        try:
            yield current
        except Exception:
            current.set_status(trace.StatusCode.ERROR)
            raise
