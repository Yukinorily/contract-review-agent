"""v1.4 P1-1: reranker provider, retrieval integration (rerank order + fallback),
and breadcrumb-aware retrieval (P1-2 section_path)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import reranker as rerank_service
from app import store
from app.config import Settings
from app.main import create_app
from app.parsers import parse_document
from app.query_service import retrieve

APP_DIR = Path(__file__).resolve().parent.parent
SAMPLE_DIR = APP_DIR / "sample_docs"


def make_settings(tmp_path, **overrides):
    values = {
        "db_path": tmp_path / "test.db",
        "qdrant_path": tmp_path / "qdrant",
        "qdrant_collection": "test_chunks",
        "embedding_provider": "local_hash",
        "hash_dim": 128,
        "llm_api_key": "",
        "chunk_size": 300,
        "chunk_overlap": 40,
        "auth_required": False,
        "seed_demo_users": False,
        "rate_limit_per_minute": 0,
        "rerank_provider": "none",
    }
    values.update(overrides)
    return Settings(**values)


def build_corpus(tmp_path):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)
    from app.embeddings import build_embedding_provider
    from app.index import make_vector_store

    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    for name in ("员工年假与请假制度.md", "研发环境VPN与权限申请指南.md", "生产变更与故障响应规范.md"):
        from app.ingest import ingest_file

        ingest_file(settings, SAMPLE_DIR / name, provider=provider, vector_store=vector_store)
    return settings, provider, vector_store


# ---------------------------------------------------------------- provider unit
def test_provider_resolution_and_none_passthrough(tmp_path):
    settings = make_settings(tmp_path, rerank_provider="auto", llm_api_key="")
    assert rerank_service.build_reranker(settings).enabled is False
    # from_env defaults APP_RERANK_API_KEY to the LLM key; direct construction is literal.
    settings = make_settings(tmp_path, rerank_provider="auto", rerank_api_key="sk-test")
    resolved = rerank_service.build_reranker(settings)
    assert resolved.primary_backend == "dashscope"
    settings = make_settings(tmp_path, rerank_provider="none", rerank_api_key="sk-test")
    provider = rerank_service.build_reranker(settings)
    assert provider.enabled is False and provider.backends == []
    assert provider.rerank("q", ["a", "b"], top_n=2) is None


def test_dashscope_rerank_parses_results(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, rerank_provider="dashscope", rerank_api_key="sk-test")

    def fake_post(url, headers=None, json=None, timeout=None):
        assert url.endswith("/api/v1/services/rerank/text-rerank/text-rerank")
        assert json["model"] == settings.rerank_model
        assert json["input"]["query"] == "年假"
        assert json["parameters"]["top_n"] == 2

        class Response:
            status_code = 200

            def json(self):
                return {
                    "output": {
                        "results": [
                            {"index": 2, "relevance_score": 0.9},
                            {"index": 0, "relevance_score": 0.4},
                        ]
                    },
                    "usage": {"total_tokens": 42},
                }

        return Response()

    monkeypatch.setattr(rerank_service.httpx, "post", fake_post)
    provider = rerank_service.build_reranker(settings)
    ranked = provider.rerank("年假", ["a", "b", "c"], top_n=2)
    assert ranked == [(2, 0.9), (0, 0.4)]


def test_dashscope_rerank_parses_legacy_shape_and_errors(tmp_path, monkeypatch):
    settings = make_settings(tmp_path, rerank_provider="dashscope", rerank_api_key="sk-test")

    def legacy_post(url, headers=None, json=None, timeout=None):
        class Response:
            status_code = 200

            def json(self):
                return {"data": {"rerank": [{"index": 1, "relevance_score": 0.8}, {"index": 0, "relevance_score": 0.1}]}}

        return Response()

    monkeypatch.setattr(rerank_service.httpx, "post", legacy_post)
    assert rerank_service.build_reranker(settings).rerank("q", ["a", "b"], 2) == [(1, 0.8), (0, 0.1)]

    def error_post(url, headers=None, json=None, timeout=None):
        class Response:
            status_code = 429
            text = "rate limited"

        return Response()

    monkeypatch.setattr(rerank_service.httpx, "post", error_post)
    with pytest.raises(rerank_service.RerankError):
        rerank_service.build_reranker(settings).rerank("q", ["a"], 1)


# ---------------------------------------------------------- retrieval pipeline
def test_retrieve_uses_rerank_order_and_falls_back_on_error(tmp_path, monkeypatch):
    settings, provider, vector_store = build_corpus(tmp_path)
    settings = make_settings(
        tmp_path / "x" if False else settings.db_path.parent,
        db_path=settings.db_path,
        qdrant_path=settings.qdrant_path,
        rerank_provider="dashscope",
        rerank_api_key="sk-test",
    )

    result = retrieve(settings, provider, vector_store, "年假有几天？", top_k=3)
    assert result["rerank"]["used"] is False
    assert result["recall_k"] == max(3, settings.rerank_candidate_k)

    # Simulate a reranker that flips the RRF order; hits must follow it.
    def fake_rerank(self, query, documents, top_n):
        return list(reversed([(index, 1.0 - index / 10) for index in range(len(documents))]))[:top_n]

    monkeypatch.setattr(rerank_service.RerankProvider, "rerank", fake_rerank)
    flipped = retrieve(settings, provider, vector_store, "年假有几天？", top_k=3)
    assert flipped["rerank"]["used"] is True
    rrf_first = result["hits"][0]["id"]
    assert flipped["hits"][0]["id"] != rrf_first or len(result["hits"]) == 1
    assert flipped["hits"][0]["rerank_score"] is not None

    # Failure path: warning recorded, RRF order kept, retrieval still answers.
    def broken_rerank(self, query, documents, top_n):
        raise rerank_service.RerankError("boom")

    monkeypatch.setattr(rerank_service.RerankProvider, "rerank", broken_rerank)
    fallback = retrieve(settings, provider, vector_store, "年假有几天？", top_k=3)
    assert fallback["rerank"]["used"] is False
    assert "rerank 失败" in (fallback["rerank"]["warning"] or "")
    assert [hit["id"] for hit in fallback["hits"]] == [hit["id"] for hit in result["hits"]]


# ------------------------------------------------------------- breadcrumbs P1-2
def test_markdown_section_path_breadcrumbs(tmp_path):
    content = (
        "# 员工制度\n\n引言内容。\n\n"
        "## 年假\n\n年假天数说明。\n\n"
        "### 申请流程\n\n具体申请步骤说明。\n"
    )
    path = tmp_path / "doc.md"
    path.write_text(content, encoding="utf-8")
    pages = parse_document("doc.md", path.read_bytes())
    by_section = {page.section: page for page in pages}
    assert by_section["申请流程"].section_path == "员工制度 / 年假 / 申请流程"
    assert by_section["年假"].section_path == "员工制度 / 年假"
    assert by_section["员工制度"].section_path == "员工制度"


def test_docx_heading_and_table_breadcrumbs(tmp_path):
    from docx import Document

    document = Document()
    document.add_heading("运维手册", level=1)
    document.add_paragraph("概述内容。")
    document.add_heading("故障响应", level=2)
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "服务"
    table.cell(0, 1).text = "状态"
    table.cell(1, 0).text = "order-service"
    table.cell(1, 1).text = "异常"
    document.add_paragraph("表格之后的内容。")
    buffer = tmp_path / "doc.docx"
    document.save(str(buffer))

    pages = parse_document("doc.docx", buffer.read_bytes())
    paths = {page.section: page.section_path for page in pages}
    assert paths["运维手册"] == "运维手册"
    assert paths["故障响应"] == "运维手册 / 故障响应"
    assert paths["表格"] == "运维手册 / 故障响应"


def test_section_path_stored_and_used_in_retrieval(tmp_path):
    settings, provider, vector_store = build_corpus(tmp_path)
    chunks = store.fetch_all_chunks(settings.db_path)
    with_path = [chunk for chunk in chunks if chunk.get("section_path")]
    assert with_path, "ingested markdown chunks should carry section_path"
    assert any("/" in (chunk["section_path"] or "") for chunk in with_path)

    result = retrieve(settings, provider, vector_store, "年假有几天？", top_k=3)
    assert result["hits"], "retrieval should answer"
    assert all("section_path" in hit for hit in result["hits"])


def test_api_citations_include_section_path(tmp_path):
    settings, provider, vector_store = build_corpus(tmp_path)
    client = TestClient(create_app(settings))
    response = client.post("/api/query", json={"question": "年假有几天？", "top_k": 3})
    assert response.status_code == 200, response.text
    citations = response.json()["citations"]
    assert citations and all("section_path" in citation for citation in citations)
