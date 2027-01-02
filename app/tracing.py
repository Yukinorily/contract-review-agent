"""OpenTelemetry tracing with GenAI semantic conventions (v1.4, P1-5).

One span per meaningful step: hybrid retrieval, rerank, LLM calls
(``gen_ai.*`` attributes), Agent/incident tool calls and workflow nodes.
Disabled by default (``APP_OTEL_ENABLED=0``): spans become no-ops with near-zero
overhead and no third-party dependency import. When enabled, the OpenTelemetry
SDK records spans; ``APP_OTEL_EXPORTER=console`` prints them (handy for local
inspection), ``none`` records without exporting (attach an OTLP exporter later
or ship the provider to a self-hosted Langfuse/Phoenix/Tempo via OTLP).

Attribute hygiene: user text is scrubbed via ``redact_logs`` and truncated
before it lands on a span, so no secrets/PII leak into trace backends.
"""
from __future__ import annotations

import contextlib
from typing import Any, Iterator

from . import redact_logs
from .config import Settings

_TRACER: Any | None = None
_PROVIDER_READY = False


def _get_tracer(settings: Settings) -> Any | None:
    """Lazily build the OTel tracer; returns None when disabled or SDK missing."""
    global _TRACER, _PROVIDER_READY
    if not settings.otel_enabled:
        return None
    if _PROVIDER_READY:
        return _TRACER
    _PROVIDER_READY = True
    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider

        provider = TracerProvider(resource=Resource.create({"service.name": settings.otel_service_name}))
        if settings.otel_exporter == "console":
            from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

            provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
        trace.set_tracer_provider(provider)
        _TRACER = trace.get_tracer("contract-review-agent")
    except Exception:  # noqa: BLE001 - tracing must never break the app
        _TRACER = None
    return _TRACER


def _attr(value: Any, *, limit: int = 200) -> Any:
    text = redact_logs.scrub_text(value)
    if isinstance(text, str) and len(text) > limit:
        text = text[:limit] + "…"
    return text


def _attrs(attributes: dict | None) -> dict:
    return {key: _attr(value) for key, value in (attributes or {}).items()}


@contextlib.contextmanager
def span(
    settings: Settings, name: str, attributes: dict | None = None
) -> Iterator[Any]:
    """Record a span when tracing is enabled; otherwise a cheap no-op."""
    tracer = _get_tracer(settings)
    if tracer is None:
        yield None
        return
    with tracer.start_as_current_span(name) as otel_span:
        for key, value in _attrs(attributes).items():
            otel_span.set_attribute(key, value)
        yield otel_span


def health_info(settings: Settings) -> dict:
    return {
        "enabled": settings.otel_enabled,
        "exporter": settings.otel_exporter if settings.otel_enabled else "none",
        "service_name": settings.otel_service_name,
        "semantic_conventions": ["gen_ai.system", "gen_ai.request.model", "gen_ai.usage.*", "app.*"],
        "pii_scrubbed": True,
        "instrumented": ["retrieval", "rerank", "llm_calls", "agent_tools", "workflow_nodes"],
    }
