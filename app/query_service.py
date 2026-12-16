"""Query orchestration: embed question -> Qdrant candidates + BM25 -> RRF -> answer."""
from __future__ import annotations

import time

from . import observability, store
from .config import Settings
from .embeddings import EmbeddingError, EmbeddingProvider, default_vector_threshold
from .generation import generate_answer
from .retrieval import hybrid_search
from .text import tokenize
from .vector_store import QdrantVectorStore, VectorStoreError


def effective_threshold(settings: Settings, provider: EmbeddingProvider) -> float:
    if settings.vector_score_threshold is not None:
        return settings.vector_score_threshold
    return default_vector_threshold(provider.name)


def retrieve(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    question: str,
    top_k: int,
) -> dict:
    """Return retrieval hits and diagnostics. Falls back to BM25-only on vector errors."""
    question = question.strip()
    threshold = effective_threshold(settings, provider)
    chunks = store.fetch_all_chunks(settings.db_path)
    base = {
        "query": question,
        "top_k": top_k,
        "threshold": threshold,
        "bm25_threshold": settings.bm25_score_threshold,
        "vector_candidates": 0,
        "warning": None,
        "hits": [],
    }
    if not chunks:
        return {**base, "status": "no_documents"}

    dense_scores: dict[int, float] = {}
    warning: str | None = None
    if tokenize(question):
        try:
            query_vector = provider.embed_query(question)
            if any(abs(value) > 0 for value in query_vector):
                limit = max(settings.qdrant_candidate_k, top_k * 4)
                scored = vector_store.search(query_vector, limit=limit)
                dense_scores = {int(chunk_id): float(score) for chunk_id, score in scored}
        except (EmbeddingError, VectorStoreError) as exc:
            warning = f"向量检索不可用，本次仅使用 BM25：{exc}"

    hits = hybrid_search(
        question,
        chunks,
        top_k=top_k,
        dense_scores=dense_scores,
        min_vector_score=threshold,
        min_bm25_score=settings.bm25_score_threshold,
    )
    return {
        **base,
        "status": "ok" if hits else "no_answer",
        "hits": hits,
        "vector_candidates": len(dense_scores),
        "warning": warning,
    }


def run_query(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    question: str,
    top_k: int | None = None,
    *,
    actor: str = "demo-user",
    record: bool = True,
) -> dict:
    started = time.perf_counter()
    question = question.strip()
    actor = (actor or "demo-user").strip()[:60] or "demo-user"
    top_k = min(top_k or settings.default_top_k, settings.max_top_k)

    retrieval_started = time.perf_counter()
    retrieval = retrieve(settings, provider, vector_store, question, top_k)
    retrieval_ms = round((time.perf_counter() - retrieval_started) * 1000, 1)

    retrieval_info = {
        "mode": "hybrid_rrf_qdrant",
        "embedding_provider": provider.name,
        "embedding_model": provider.model,
        "vector_candidates": retrieval["vector_candidates"],
        "min_vector_score": retrieval["threshold"],
        "min_bm25_score": retrieval["bm25_threshold"],
    }

    generation_ms: float | None = None
    input_tokens = 0
    output_tokens = 0
    citations: list[dict] = []

    if retrieval["status"] == "no_documents":
        result = {
            "question": question,
            "answer": "知识库还是空的，请先在左侧上传文档（支持 TXT / Markdown / PDF / DOCX）。",
            "mode": "no_documents",
            "model": None,
            "warning": retrieval["warning"],
            "citations": [],
            "retrieval": retrieval_info,
            "top_k": top_k,
        }
        status_field = "no_documents"
    elif retrieval["status"] == "no_answer":
        result = {
            "question": question,
            "answer": "没有在知识库中检索到相关内容。可以换个关键词，或确认相关文档已经上传。",
            "mode": "no_answer",
            "model": None,
            "warning": retrieval["warning"],
            "citations": [],
            "retrieval": retrieval_info,
            "top_k": top_k,
        }
        status_field = "no_answer"
    else:
        hits = retrieval["hits"]
        generation_started = time.perf_counter()
        generated = generate_answer(question, hits, settings)
        generation_ms = round((time.perf_counter() - generation_started) * 1000, 1)
        input_tokens = int(generated.get("input_tokens") or 0)
        output_tokens = int(generated.get("output_tokens") or 0)
        citations = [
            {
                "n": number,
                "chunk_id": hit["id"],
                "doc_id": hit["doc_id"],
                "filename": hit["filename"],
                "page": hit.get("page"),
                "section": hit.get("section"),
                "chunk_index": hit["chunk_index"],
                "content": hit["content"],
                "bm25_score": hit["bm25_score"],
                "vector_score": hit["vector_score"],
                "rrf_score": hit["rrf_score"],
            }
            for number, hit in enumerate(hits, start=1)
        ]
        warnings = [warning for warning in (retrieval["warning"], generated["warning"]) if warning]
        result = {
            "question": question,
            "answer": generated["answer"],
            "mode": generated["mode"],
            "model": generated["model"],
            "warning": "；".join(warnings) if warnings else None,
            "citations": citations,
            "retrieval": retrieval_info,
            "top_k": top_k,
        }
        status_field = "ok"

    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    result.update(
        {
            "latency_ms": latency_ms,
            "retrieval_ms": retrieval_ms,
            "generation_ms": generation_ms,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
    )

    if record:
        result.update(
            observability.record_query(
                settings,
                kind="rag",
                actor=actor,
                question=question,
                mode=result["mode"],
                status=status_field,
                model=result.get("model"),
                embedding_model=provider.model,
                latency_ms=latency_ms,
                retrieval_ms=retrieval_ms,
                generation_ms=generation_ms,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                citations_count=len(citations),
                warning=result.get("warning"),
                meta={
                    "top_k": top_k,
                    "retrieval": retrieval_info,
                    "vector_threshold": retrieval["threshold"],
                    "bm25_threshold": retrieval["bm25_threshold"],
                },
            )
        )
    return result
