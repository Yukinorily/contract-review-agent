"""v1.5 rerank degradation chain: auto = dashscope -> tei -> local -> RRF."""
from __future__ import annotations

from pathlib import Path

import pytest

from app import reranker as rerank_service
from app.config import Settings


def make_settings(tmp_path, **overrides):
    values = {
        "db_path": tmp_path / "test.db",
        "qdrant_path": tmp_path / "qdrant",
        "embedding_provider": "local_hash",
        "hash_dim": 64,
        "auth_required": False,
        "seed_demo_users": False,
        "rate_limit_per_minute": 0,
        "rerank_provider": "auto",
        "rerank_api_key": "",
        "rerank_tei_url": "",
        "rerank_local_model_path": tmp_path / "models" / "missing.onnx",
    }
    values.update(overrides)
    return Settings(**values)


def test_auto_chain_resolution(tmp_path):
    settings = make_settings(tmp_path)
    provider = rerank_service.build_reranker(settings)
    assert provider.enabled is False and provider.backends == []

    settings = make_settings(tmp_path, rerank_api_key="sk-test")
    provider = rerank_service.build_reranker(settings)
    assert provider.backends == ["dashscope"]

    settings = make_settings(tmp_path, rerank_api_key="sk-test", rerank_tei_url="http://tei:80")
    assert rerank_service.build_reranker(settings).backends == ["dashscope", "tei"]

    model_path = tmp_path / "models" / "bge-reranker-v2-m3-int8.onnx"
    model_path.parent.mkdir(parents=True, exist_ok=True)
    model_path.write_bytes(b"stub")
    settings = make_settings(
        tmp_path, rerank_api_key="sk-test", rerank_tei_url="http://tei:80",
        rerank_local_model_path=model_path,
    )
    provider = rerank_service.build_reranker(settings)
    assert provider.backends == ["dashscope", "tei", "local"]

    settings = make_settings(tmp_path, rerank_provider="local", rerank_local_model_path=model_path)
    assert rerank_service.build_reranker(settings).backends == ["local"]


def test_tei_backend_parses_scored_list(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, rerank_provider="tei", rerank_tei_url="http://tei:80")

    def fake_post(url, headers=None, json=None, timeout=None):
        assert url == "http://tei:80/rerank"
        assert json["query"] == "年假"
        assert json["texts"] == ["a", "b", "c"]

        class Response:
            status_code = 200

            def json(self):
                return [
                    {"index": 2, "score": 0.95},
                    {"index": 0, "score": 0.30},
                    {"index": 1, "score": 0.10},
                ]

        return Response()

    monkeypatch.setattr(rerank_service.httpx, "post", fake_post)
    ranked = rerank_service.build_reranker(settings).rerank("年假", ["a", "b", "c"], top_n=2)
    assert ranked == [(2, 0.95), (0, 0.30)]


def test_chain_falls_through_from_dashscope_to_tei(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, rerank_api_key="sk-test", rerank_tei_url="http://tei:80")
    calls: list[str] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        if url.startswith("https://dashscope.aliyuncs.com"):
            calls.append("dashscope")

            class Bad:
                status_code = 500
                text = "boom"

            return Bad()
        calls.append("tei")

        class Good:
            status_code = 200

            def json(self):
                return [{"index": 1, "score": 0.9}, {"index": 0, "score": 0.2}]

        return Good()

    monkeypatch.setattr(rerank_service.httpx, "post", fake_post)
    ranked = rerank_service.build_reranker(settings).rerank("q", ["a", "b"], top_n=2)
    assert calls == ["dashscope", "tei"]
    assert ranked == [(1, 0.9), (0, 0.2)]


def test_all_backends_failing_raises_and_retrieval_recovers(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, rerank_api_key="sk-test", rerank_tei_url="http://tei:80")

    def always_fail(url, headers=None, json=None, timeout=None):
        class Bad:
            status_code = 500
            text = "down"

        return Bad()

    monkeypatch.setattr(rerank_service.httpx, "post", always_fail)
    provider = rerank_service.build_reranker(settings)
    with pytest.raises(rerank_service.RerankError):
        provider.rerank("q", ["a"], top_n=1)

    # The retrieval pipeline must still answer (pure RRF) with a warning.
    from app import store
    from app.embeddings import build_embedding_provider
    from app.index import make_vector_store
    from app.ingest import ingest_bytes
    from app.query_service import retrieve

    settings = make_settings(
        tmp_path, rerank_api_key="sk-test", rerank_tei_url="http://tei:80",
        llm_api_key="",
    )
    store.init_db(settings.db_path)
    embedding = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, embedding)
    sample = Path(__file__).resolve().parent.parent / "sample_docs" / "员工年假与请假制度.md"
    ingest_bytes(settings, "员工年假与请假制度.md", sample.read_bytes(),
                 provider=embedding, vector_store=vector_store)
    result = retrieve(settings, embedding, vector_store, "年假有几天？", top_k=3)
    assert result["status"] == "ok" and result["hits"]
    assert "rerank 失败" in (result["rerank"]["warning"] or "")
    assert result["rerank"]["used"] is False


def test_local_backend_requires_model_and_optional_deps(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, rerank_provider="local")
    provider = rerank_service.build_reranker(settings)
    with pytest.raises(rerank_service.RerankError):
        provider.rerank("q", ["a"], top_n=1)  # model file missing
