"""Tracing: follow one request through the web app, the recommender and the notifier.

A trace is a tree of spans, and a span is one timed step ("this request", "that Claude
call"). Every span carries the id of its trace. Inside one process that id travels by itself.
Between services we hand it over, in the standard `traceparent` format:
- over HTTP, in a header (``headers``)
- through the queue, in the job's `trace` column (``current``)

Spans go to Jaeger when BOOKFINDER_OTLP_ENDPOINT is set. Otherwise every call here does
nothing. Sending happens in the background, and if Jaeger is down the spans are dropped, so
tracing can never slow down or break the app.

FastAPI and the Anthropic SDK make their own spans: one per request, Claude call and tool call.
We add the rest: jobs and the Hardcover sync.

Never put private notes, visitors' names or addresses in a span.
"""

from __future__ import annotations

from collections.abc import MutableMapping
from typing import Any

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from bookfinder.config import settings

tracer = trace.get_tracer("bookfinder")
_format = TraceContextTextMapPropagator()


def setup(service: str) -> None:
    """Call once per process, before any work. `service` is the name shown in Jaeger."""
    if not settings.otlp_endpoint:
        return
    provider = TracerProvider(resource=Resource.create({"service.name": service}))
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=settings.otlp_endpoint, timeout=3))
    )
    trace.set_tracer_provider(provider)


def not_worth_tracing(scope: MutableMapping[str, Any]) -> bool:
    """Trace requests that start some work, and calls between our services. Jaeger keeps a
    limited number of traces, and page views (and bots) would push the useful ones out."""
    return scope.get("method") in ("GET", "HEAD") and not scope["path"].startswith("/internal/")


def headers() -> dict[str, str]:
    """The current trace as HTTP headers, for a call to another of our services."""
    carrier: dict[str, str] = {}
    _format.inject(carrier)
    return carrier


def current() -> str | None:
    """The current trace as one string, to store with a job. None when tracing is off."""
    return headers().get("traceparent")


def resume(traceparent: str | None) -> Context:
    """The context to start a span in, so it joins the trace another service began."""
    return _format.extract({"traceparent": traceparent} if traceparent else {}, Context())


def trace_id(traceparent: str | None) -> str | None:
    """The part to search for in Jaeger: 00-<trace id>-<span id>-<flags>."""
    return traceparent.split("-")[1] if traceparent else None


def failed(span: Span, exc: Exception) -> None:
    """Mark a span red for an error that is handled, not raised further."""
    span.record_exception(exc)
    span.set_status(Status(StatusCode.ERROR, str(exc)[:200]))
