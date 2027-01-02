"""Cross-encoder reranker (v1.4, P1-1).

Pipeline: hybrid recall (BM25 + vector, RRF) keeps a wider candidate pool
(``APP_RERANK_CANDIDATE_K``, default 20); a cross-encoder then re-scores
query↔chunk relevance and the final ``top_k`` hits come from the reranked
order. This is the standard 2026 RAG shape (recall wide, rank narrow).

Provider: DashScope ``gte-rerank-v2`` HTTP API (native DashScope endpoint,
Bearer key). ``APP_RERANK_PROVIDER=auto`` (default) enables DashScope when a
key is present and falls back to ``none`` otherwise, so offline/CI runs keep
the pure RRF order. Any rerank failure degrades to RRF order with a warning —
retrieval never breaks because of the reranker.
"""
from __future__ import annotations

import httpx

from . import tracing
from .config import Settings


class RerankError(RuntimeError):
    """Rerank API failure; callers fall back to the RRF ordering."""


class RerankProvider:
    def __init__(self, settings: Settings) -> None:
        choice = (settings.rerank_provider or "auto").strip().lower()
        if choice == "auto":
            choice = "dashscope" if settings.rerank_api_key.strip() else "none"
        if choice not in {"none", "dashscope"}:
            choice = "none"
        self.name = choice
        self.model = settings.rerank_model
        self._settings = settings

    @property
    def enabled(self) -> bool:
        return self.name != "none"

    def rerank(self, query: str, documents: list[str], top_n: int) -> list[tuple[int, float]] | None:
        """Return ``[(index, relevance_score)]`` sorted by score, or ``None``.

        ``None`` means "no reranking" (provider disabled) and callers keep the
        original order. API errors raise :class:`RerankError`.
        """
        if not self.enabled or not documents:
            return None
        top_n = max(1, min(int(top_n), len(documents)))
        payload = {
            "model": self.model,
            "input": {
                "query": query,
                "documents": [str(document) for document in documents],
            },
            "parameters": {"return_documents": False, "top_n": top_n},
        }
        with tracing.span(
            self._settings,
            "app.rerank",
            {
                "gen_ai.system": "dashscope",
                "gen_ai.request.model": self.model,
                "app.rerank.candidates": len(documents),
                "app.rerank.top_n": top_n,
            },
        ) as span:
            try:
                response = httpx.post(
                    f"{self._settings.rerank_base_url}/api/v1/services/rerank/text-rerank/text-rerank",
                    headers={
                        "Authorization": f"Bearer {self._settings.rerank_api_key}",
                        "Content-Type": "application/json",
                    },
                    json=payload,
                    timeout=self._settings.rerank_timeout,
                )
            except httpx.HTTPError as exc:
                if span is not None:
                    span.set_attribute("app.rerank.error", type(exc).__name__)
                raise RerankError(f"rerank 请求失败：{type(exc).__name__}: {str(exc)[:140]}") from exc
            if response.status_code >= 400:
                detail = response.text[:200].replace("\n", " ").strip()
                if span is not None:
                    span.set_attribute("app.rerank.error", f"http_{response.status_code}")
                raise RerankError(f"rerank 返回 {response.status_code}：{detail}")
            try:
                body = response.json()
            except ValueError as exc:
                raise RerankError("rerank 响应不是 JSON") from exc
            results = None
            output = body.get("output") if isinstance(body, dict) else None
            if isinstance(output, dict):
                results = output.get("results")
            if results is None and isinstance(body, dict):
                data = body.get("data")
                if isinstance(data, dict):
                    results = data.get("rerank")
            if not isinstance(results, list):
                raise RerankError("rerank 响应缺少 results/rerank 字段")
            ranked: list[tuple[int, float]] = []
            for item in results:
                try:
                    index = int(item["index"])
                    score = float(item["relevance_score"])
                except (KeyError, TypeError, ValueError):
                    continue
                if 0 <= index < len(documents):
                    ranked.append((index, score))
            ranked.sort(key=lambda pair: pair[1], reverse=True)
            if span is not None:
                span.set_attribute("app.rerank.results", len(ranked))
            return ranked[:top_n]


def build_reranker(settings: Settings) -> RerankProvider:
    return RerankProvider(settings)
