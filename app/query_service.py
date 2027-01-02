"""Query orchestration: embed question -> Qdrant candidates + BM25 -> RRF -> answer.

v0.5 adds:
- document-level ACL filtering applied to BOTH BM25 and Qdrant recall,
- prompt-injection input screening,
- daily request/cost budget guard (degrades to offline extractive mode),
- SSE streaming variant ``run_query_stream``.
"""
from __future__ import annotations

import time

from . import observability, reranker as rerank_service, store, tracing
from .config import Settings
from .embeddings import EmbeddingError, EmbeddingProvider, default_vector_threshold
from .generation import extractive_answer, generate_answer, stream_llm
from .guardrails import screen_question
from .retrieval import hybrid_search
from .reranker import RerankError
from .security import user_acl
from .text import tokenize
from .vector_store import QdrantVectorStore, VectorStoreError

BLOCKED_ANSWER = "请求包含疑似提示词注入或越权指令，已被安全策略拦截，请改为正常提问。"


def effective_threshold(settings: Settings, provider: EmbeddingProvider) -> float:
    if settings.vector_score_threshold is not None:
        return settings.vector_score_threshold
    return default_vector_threshold(provider.name)


def active_actor(user: dict | None, fallback: str | None = None) -> str:
    if user and not user.get("anonymous") and user.get("username"):
        return str(user["username"])[:60]
    return (fallback or "demo-user").strip()[:60] or "demo-user"


def retrieve(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    question: str,
    top_k: int,
    *,
    acl: dict | None = None,
) -> dict:
    """Return retrieval hits and diagnostics (traced via OTel when enabled)."""
    with tracing.span(
        settings,
        "app.retrieval",
        {
            "app.query": question,
            "app.retrieval.top_k": top_k,
            "app.retrieval.provider": provider.name,
        },
    ) as otel_span:
        result = _retrieve(settings, provider, vector_store, question, top_k, acl=acl)
        if otel_span is not None:
            otel_span.set_attribute("app.retrieval.hits", len(result.get("hits") or []))
            otel_span.set_attribute("app.retrieval.status", str(result.get("status")))
            rerank_meta = result.get("rerank") or {}
            otel_span.set_attribute("app.retrieval.rerank_used", bool(rerank_meta.get("used")))
        return result


def _retrieve(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    question: str,
    top_k: int,
    *,
    acl: dict | None = None,
) -> dict:
    """Hybrid recall (BM25 + vector, RRF) -> optional cross-encoder rerank -> top_k."""
    question = question.strip()
    acl = acl or {"is_admin": True, "departments": None, "classifications": None}
    threshold = effective_threshold(settings, provider)
    chunks = store.fetch_chunks(
        settings.db_path,
        departments=acl.get("departments"),
        classifications=acl.get("classifications"),
    )
    base = {
        "query": question,
        "top_k": top_k,
        "threshold": threshold,
        "bm25_threshold": settings.bm25_score_threshold,
        "vector_candidates": 0,
        "warning": None,
        "hits": [],
        "visible_chunks": len(chunks),
        "acl_filtered": acl.get("departments") is not None
        or acl.get("classifications") is not None,
    }
    if not chunks:
        total = store.corpus_stats(settings.db_path)["chunks"]
        if total == 0:
            return {**base, "status": "no_documents"}
        return {
            **base,
            "status": "no_answer",
            "warning": "当前账号可见范围内没有文档（受部门 / 密级限制）",
        }

    dense_scores: dict[int, float] = {}
    warning: str | None = None
    rerank_provider = rerank_service.build_reranker(settings)
    # P1-1: recall wide (top `rerank_candidate_k` fused candidates), then let the
    # cross-encoder pick the final top_k. Without a reranker this stays top_k.
    recall_k = max(top_k, settings.rerank_candidate_k) if rerank_provider.enabled else top_k
    if tokenize(question):
        try:
            query_vector = provider.embed_query(question)
            if any(abs(value) > 0 for value in query_vector):
                limit = max(settings.qdrant_candidate_k, recall_k * 2)
                scored = vector_store.search(
                    query_vector,
                    limit=limit,
                    allowed_departments=acl.get("departments"),
                    allowed_classifications=acl.get("classifications"),
                )
                dense_scores = {int(chunk_id): float(score) for chunk_id, score in scored}
        except (EmbeddingError, VectorStoreError) as exc:
            warning = f"向量检索不可用，本次仅使用 BM25：{exc}"

    hits = hybrid_search(
        question,
        chunks,
        top_k=recall_k,
        dense_scores=dense_scores,
        min_vector_score=threshold,
        min_bm25_score=settings.bm25_score_threshold,
    )

    rerank_meta: dict = {
        "provider": rerank_provider.name,
        "model": rerank_provider.model if rerank_provider.enabled else None,
        "candidates": len(hits),
        "used": False,
        "warning": None,
    }
    if rerank_provider.enabled and hits:
        try:
            ranked = rerank_provider.rerank(question, [hit["content"] for hit in hits], top_n=top_k)
            if ranked:
                hits = [{**hits[index], "rerank_score": round(score, 4)} for index, score in ranked]
                rerank_meta["used"] = True
        except RerankError as exc:
            rerank_meta["warning"] = f"rerank 失败，已回退 RRF 排序：{exc}"
    elif rerank_provider.enabled:
        rerank_meta["candidates"] = 0

    # v1.5 small-to-big: attach the parent chunk content for generation while the
    # citation keeps pointing at the precise child chunk.
    if settings.parent_retrieval and hits:
        parent_ids = [int(hit.get("parent_id") or 0) for hit in hits]
        parents = store.fetch_chunk_parents(settings.db_path, parent_ids)
        for hit in hits:
            parent = parents.get(int(hit.get("parent_id") or 0))
            if parent:
                hit["parent_content"] = parent["content"]
                hit["parent_chars"] = int(parent.get("char_count") or 0)

    return {
        **base,
        "status": "ok" if hits else "no_answer",
        "hits": hits,
        "vector_candidates": len(dense_scores),
        "warning": warning,
        "rerank": rerank_meta,
        "recall_k": recall_k,
    }


def build_citations(hits: list[dict]) -> list[dict]:
    return [
        {
            "n": number,
            "chunk_id": hit["id"],
            "doc_id": hit["doc_id"],
            "filename": hit["filename"],
            "page": hit.get("page"),
            "section": hit.get("section"),
            "section_path": hit.get("section_path"),
            "chunk_index": hit["chunk_index"],
            "content": hit["content"],
            "bm25_score": hit["bm25_score"],
            "vector_score": hit["vector_score"],
            "rrf_score": hit["rrf_score"],
            "rerank_score": hit.get("rerank_score"),
            "department": hit.get("department"),
            "classification": hit.get("classification"),
        }
        for number, hit in enumerate(hits, start=1)
    ]


def _retrieval_info(provider: EmbeddingProvider, retrieval: dict, acl: dict) -> dict:
    info = {
        "mode": "hybrid_rrf_qdrant",
        "embedding_provider": provider.name,
        "embedding_model": provider.model,
        "vector_candidates": retrieval["vector_candidates"],
        "min_vector_score": retrieval["threshold"],
        "min_bm25_score": retrieval["bm25_threshold"],
        "visible_chunks": retrieval["visible_chunks"],
        "acl_filtered": retrieval["acl_filtered"],
        "recall_k": retrieval.get("recall_k"),
        "rerank": retrieval.get("rerank"),
    }
    return info


def _blocked_result(question: str, top_k: int, reason: str) -> dict:
    return {
        "question": question,
        "answer": BLOCKED_ANSWER,
        "mode": "blocked",
        "model": None,
        "warning": f"安全策略拦截：{reason}",
        "citations": [],
        "retrieval": {"mode": "blocked", "guardrail": reason},
        "top_k": top_k,
        "input_tokens": 0,
        "output_tokens": 0,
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
    user: dict | None = None,
    acl: dict | None = None,
) -> dict:
    started = time.perf_counter()
    question = question.strip()
    actor = active_actor(user, actor)
    top_k = min(top_k or settings.default_top_k, settings.max_top_k)
    acl = acl or user_acl(user)

    blocked_reason = screen_question(question)
    if blocked_reason:
        result = _blocked_result(question, top_k, blocked_reason)
        result.update({"latency_ms": round((time.perf_counter() - started) * 1000, 1)})
        store.audit(
            settings.db_path,
            actor,
            "input_blocked",
            {"question": question[:200], "reason": blocked_reason, "channel": "rag"},
            "blocked",
        )
        if record:
            result.update(
                observability.record_query(
                    settings,
                    kind="rag",
                    actor=actor,
                    question=question,
                    mode=result["mode"],
                    status="blocked",
                    model=None,
                    embedding_model=provider.model,
                    latency_ms=result["latency_ms"],
                    warning=result["warning"],
                    meta={"guardrail": blocked_reason, "acl_filtered": acl.get("departments") is not None},
                )
            )
        return result

    retrieval_started = time.perf_counter()
    retrieval = retrieve(settings, provider, vector_store, question, top_k, acl=acl)
    retrieval_ms = round((time.perf_counter() - retrieval_started) * 1000, 1)
    retrieval_info = _retrieval_info(provider, retrieval, acl)

    generation_ms: float | None = None
    input_tokens = 0
    output_tokens = 0
    citations: list[dict] = []
    budget = observability.budget_status(settings)
    meta_extra = {
        "top_k": top_k,
        "retrieval": retrieval_info,
        "vector_threshold": retrieval["threshold"],
        "bm25_threshold": retrieval["bm25_threshold"],
        "budget_exceeded": budget["exceeded"],
    }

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
        if budget["exceeded"]:
            generated = {
                "answer": extractive_answer(hits),
                "mode": "offline_extractive",
                "model": None,
                "warning": f"已达到{settings_budget_label(budget)}，本次使用离线片段模式",
                "input_tokens": 0,
                "output_tokens": 0,
            }
        else:
            generated = generate_answer(question, hits, settings)
        generation_ms = round((time.perf_counter() - generation_started) * 1000, 1)
        input_tokens = int(generated.get("input_tokens") or 0)
        output_tokens = int(generated.get("output_tokens") or 0)
        citations = build_citations(hits)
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
                meta=meta_extra,
            )
        )
    return result


def settings_budget_label(budget: dict) -> str:
    limits = budget.get("limits") or {}
    parts = []
    if limits.get("daily_request_limit"):
        parts.append(f"每日请求上限（{limits['daily_request_limit']} 次）")
    if limits.get("daily_cost_limit"):
        parts.append(f"每日费用上限（{limits['daily_cost_limit']} {limits.get('currency') or ''}）".strip())
    return "、".join(parts) or "每日调用预算上限"


def run_query_stream(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    question: str,
    top_k: int | None = None,
    *,
    actor: str = "demo-user",
    user: dict | None = None,
    acl: dict | None = None,
):
    """Generator yielding {"event": "meta"|"delta"|"done", "data": ...} for SSE."""
    started = time.perf_counter()
    question = question.strip()
    actor = active_actor(user, actor)
    top_k = min(top_k or settings.default_top_k, settings.max_top_k)
    acl = acl or user_acl(user)

    def elapsed() -> float:
        return round((time.perf_counter() - started) * 1000, 1)

    blocked_reason = screen_question(question)
    if blocked_reason:
        result = _blocked_result(question, top_k, blocked_reason)
        result["latency_ms"] = elapsed()
        store.audit(
            settings.db_path,
            actor,
            "input_blocked",
            {"question": question[:200], "reason": blocked_reason, "channel": "rag_stream"},
            "blocked",
        )
        result.update(
            observability.record_query(
                settings,
                kind="rag",
                actor=actor,
                question=question,
                mode=result["mode"],
                status="blocked",
                model=None,
                embedding_model=provider.model,
                latency_ms=result["latency_ms"],
                warning=result["warning"],
                meta={"guardrail": blocked_reason, "stream": True},
            )
        )
        yield {"event": "done", "data": result}
        return

    retrieval_started = time.perf_counter()
    retrieval = retrieve(settings, provider, vector_store, question, top_k, acl=acl)
    retrieval_ms = round((time.perf_counter() - retrieval_started) * 1000, 1)
    retrieval_info = _retrieval_info(provider, retrieval, acl)
    hits = retrieval.get("hits") or []
    citations = build_citations(hits)
    budget = observability.budget_status(settings)
    yield {
        "event": "meta",
        "data": {
            "question": question,
            "top_k": top_k,
            "retrieval": retrieval_info,
            "retrieval_ms": retrieval_ms,
            "citations_count": len(citations),
            "warning": retrieval["warning"],
            "budget_exceeded": budget["exceeded"],
        },
    }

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
            "latency_ms": elapsed(),
            "retrieval_ms": retrieval_ms,
            "generation_ms": 0.0,
            "input_tokens": 0,
            "output_tokens": 0,
        }
        result.update(
            observability.record_query(
                settings,
                kind="rag",
                actor=actor,
                question=question,
                mode=result["mode"],
                status="no_documents",
                model=None,
                embedding_model=provider.model,
                latency_ms=result["latency_ms"],
                retrieval_ms=retrieval_ms,
                generation_ms=0.0,
                warning=result["warning"],
                meta={"top_k": top_k, "retrieval": retrieval_info, "stream": True},
            )
        )
        yield {"event": "done", "data": result}
        return

    if retrieval["status"] == "no_answer":
        result = {
            "question": question,
            "answer": "没有在知识库中检索到相关内容。可以换个关键词，或确认相关文档已经上传。",
            "mode": "no_answer",
            "model": None,
            "warning": retrieval["warning"],
            "citations": [],
            "retrieval": retrieval_info,
            "top_k": top_k,
            "latency_ms": elapsed(),
            "retrieval_ms": retrieval_ms,
            "generation_ms": 0.0,
            "input_tokens": 0,
            "output_tokens": 0,
        }
        result.update(
            observability.record_query(
                settings,
                kind="rag",
                actor=actor,
                question=question,
                mode=result["mode"],
                status="no_answer",
                model=None,
                embedding_model=provider.model,
                latency_ms=result["latency_ms"],
                retrieval_ms=retrieval_ms,
                generation_ms=0.0,
                warning=result["warning"],
                meta={"top_k": top_k, "retrieval": retrieval_info, "stream": True},
            )
        )
        yield {"event": "done", "data": result}
        return

    generation_started = time.perf_counter()
    final: dict | None = None
    emitted_delta = False
    if budget["exceeded"]:
        answer = extractive_answer(hits)
        emitted_delta = True
        yield {"event": "delta", "data": {"text": answer}}
        final = {
            "answer": answer,
            "mode": "offline_extractive",
            "model": None,
            "warning": f"已达到{settings_budget_label(budget)}，本次使用离线片段模式",
            "input_tokens": 0,
            "output_tokens": 0,
        }
    else:
        for event in stream_llm(question, hits, settings):
            if event.get("type") == "delta":
                emitted_delta = True
                yield {"event": "delta", "data": {"text": event["text"]}}
            elif event.get("type") == "done":
                final = event
    generation_ms = round((time.perf_counter() - generation_started) * 1000, 1)
    final = final or {
        "answer": extractive_answer(hits),
        "mode": "offline_extractive",
        "model": None,
        "warning": "LLM 未返回结果，已切换为离线片段模式",
        "input_tokens": 0,
        "output_tokens": 0,
    }
    if not emitted_delta and final.get("answer"):
        yield {"event": "delta", "data": {"text": final["answer"]}}
    warnings = [warning for warning in (retrieval["warning"], final.get("warning")) if warning]
    result = {
        "question": question,
        "answer": final["answer"],
        "mode": final["mode"],
        "model": final["model"],
        "warning": "；".join(warnings) if warnings else None,
        "citations": citations,
        "retrieval": retrieval_info,
        "top_k": top_k,
        "latency_ms": elapsed(),
        "retrieval_ms": retrieval_ms,
        "generation_ms": generation_ms,
        "input_tokens": int(final.get("input_tokens") or 0),
        "output_tokens": int(final.get("output_tokens") or 0),
        "stream": True,
    }
    result.update(
        observability.record_query(
            settings,
            kind="rag",
            actor=actor,
            question=question,
            mode=result["mode"],
            status="ok",
            model=result.get("model"),
            embedding_model=provider.model,
            latency_ms=result["latency_ms"],
            retrieval_ms=retrieval_ms,
            generation_ms=generation_ms,
            input_tokens=result["input_tokens"],
            output_tokens=result["output_tokens"],
            citations_count=len(citations),
            warning=result.get("warning"),
            meta={
                "top_k": top_k,
                "retrieval": retrieval_info,
                "vector_threshold": retrieval["threshold"],
                "bm25_threshold": retrieval["bm25_threshold"],
                "budget_exceeded": budget["exceeded"],
                "stream": True,
            },
        )
    )
    yield {"event": "done", "data": result}
