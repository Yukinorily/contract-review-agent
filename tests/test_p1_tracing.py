"""v1.4 P1-5: OTel tracing spans (no-op when disabled, gen_ai.* attributes and
scrubbed text when enabled)."""
from __future__ import annotations

from pathlib import Path

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import store, tracing
from app.config import Settings


def make_settings(tmp_path, **overrides):
    values = {
        "db_path": tmp_path / "test.db",
        "qdrant_path": tmp_path / "qdrant",
        "qdrant_collection": "test_chunks",
        "embedding_provider": "local_hash",
        "hash_dim": 128,
        "llm_api_key": "",
        "auth_required": False,
        "seed_demo_users": False,
        "rate_limit_per_minute": 0,
        "otel_enabled": False,
        "otel_exporter": "none",
    }
    values.update(overrides)
    return Settings(**values)


def test_span_is_noop_when_disabled(tmp_path):
    settings = make_settings(tmp_path)
    with tracing.span(settings, "app.test", {"app.query": "hello"}) as otel_span:
        assert otel_span is None
    assert tracing.health_info(settings)["enabled"] is False


def test_enabled_spans_record_attributes_with_scrubbing(tmp_path):
    settings = make_settings(tmp_path, otel_enabled=True, otel_exporter="none")
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test")

    original = tracing._get_tracer
    tracing._get_tracer = lambda _settings: tracer  # type: ignore[assignment]
    try:
        with tracing.span(
            settings,
            "gen_ai.chat",
            {
                "gen_ai.system": "openai_compatible",
                "gen_ai.request.model": settings.llm_model,
                "app.query": "我的 key 是 sk-abcdef123456 请保存",
            },
        ) as otel_span:
            otel_span.set_attribute("gen_ai.usage.input_tokens", 12)
        assert otel_span is not None
    finally:
        tracing._get_tracer = original  # type: ignore[assignment]
        provider.shutdown()

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "gen_ai.chat"
    attributes = dict(span.attributes)
    assert attributes["gen_ai.system"] == "openai_compatible"
    assert attributes["gen_ai.usage.input_tokens"] == 12
    assert "sk-abcdef123456" not in str(attributes["app.query"])
    assert "***REDACTED***" in str(attributes["app.query"])


def test_retrieval_emits_retrieval_span_when_enabled(tmp_path):
    settings = make_settings(tmp_path, otel_enabled=True, otel_exporter="none")
    store.init_db(settings.db_path)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test")

    original = tracing._get_tracer
    tracing._get_tracer = lambda _settings: tracer  # type: ignore[assignment]
    try:
        from app.embeddings import build_embedding_provider
        from app.index import make_vector_store
        from app.ingest import ingest_file

        embedding = build_embedding_provider(settings)
        vector_store = make_vector_store(settings, embedding)
        sample = Path(__file__).resolve().parent.parent / "sample_docs" / "员工年假与请假制度.md"
        ingest_file(settings, sample, provider=embedding, vector_store=vector_store)

        from app.query_service import retrieve

        result = retrieve(settings, embedding, vector_store, "年假有几天？", top_k=3)
        assert result["status"] == "ok"
    finally:
        tracing._get_tracer = original  # type: ignore[assignment]
        provider.shutdown()

    names = [span.name for span in exporter.get_finished_spans()]
    assert "app.retrieval" in names
