"""Cross-encoder reranker with a degradation chain (v1.4/v1.5, P1-1).

Pipeline: hybrid recall keeps a wide candidate pool (``APP_RERANK_CANDIDATE_K``,
default 20); a cross-encoder re-scores query↔chunk relevance and the final
``top_k`` hits follow the reranked order.

Backends (``APP_RERANK_PROVIDER``):

- ``dashscope``  – DashScope `gte-rerank-v2` HTTP API (Bearer key).
- ``tei``        – HuggingFace Text Embeddings Inference ``POST /rerank``
                   (``APP_RERANK_TEI_URL``), ideal for a production container.
- ``local``      – ONNX INT8 cross-encoder on CPU via onnxruntime + tokenizers
                   (``APP_RERANK_LOCAL_MODEL_PATH``, e.g. the 544MB
                   bge-reranker-v2-m3 INT8 export; ordering identical to FP32
                   per the official verification data). Dependencies are optional
                   (requirements-rerank-local.txt) and imported lazily.

``auto`` builds the chain ``dashscope -> tei -> local`` (skipping unavailable
ones) and falls through on per-request errors, finally raising RerankError so
the caller degrades to the pure RRF order. Retrieval never breaks because of a
reranker failure.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import httpx

from . import tracing
from .config import Settings


class RerankError(RuntimeError):
    """Rerank backend failure; callers fall back to the RRF ordering."""


class RerankProvider:
    _LOCAL_CACHE: dict[str, tuple] = {}

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        choice = (settings.rerank_provider or "auto").strip().lower()
        if choice not in {"auto", "none", "dashscope", "tei", "local"}:
            choice = "auto"
        self.name = choice
        self.backends: list[str] = self._resolve_backends(choice, settings)
        self.model = self._primary_model(settings)

    # ------------------------------------------------------------------ setup
    @staticmethod
    def _resolve_backends(choice: str, settings: Settings) -> list[str]:
        if choice == "none":
            return []
        if choice != "auto":
            return [choice]
        chain: list[str] = []
        if settings.rerank_api_key.strip():
            chain.append("dashscope")
        if settings.rerank_tei_url.strip():
            chain.append("tei")
        if settings.rerank_local_model_path and Path(settings.rerank_local_model_path).exists():
            chain.append("local")
        return chain

    def _primary_model(self, settings: Settings) -> str:
        if self.backends and self.backends[0] == "dashscope":
            return settings.rerank_model
        if self.backends and self.backends[0] == "tei":
            return "tei-reranker"
        if self.backends and self.backends[0] == "local":
            return Path(settings.rerank_local_model_path).name
        return settings.rerank_model

    @property
    def enabled(self) -> bool:
        return bool(self.backends)

    @property
    def primary_backend(self) -> str:
        return self.backends[0] if self.backends else "none"

    # ---------------------------------------------------------------- public
    def rerank(self, query: str, documents: list[str], top_n: int) -> list[tuple[int, float]] | None:
        """Return ``[(index, relevance_score)]`` sorted by score.

        ``None`` means "no reranking" (provider disabled). Raises RerankError
        only when every configured backend fails, so the caller falls back to
        the RRF order with a warning.
        """
        if not self.enabled or not documents:
            return None
        top_n = max(1, min(int(top_n), len(documents)))
        last_error: Exception | None = None
        for backend in self.backends:
            try:
                if backend == "dashscope":
                    return self._rerank_dashscope(query, documents, top_n)
                if backend == "tei":
                    return self._rerank_tei(query, documents, top_n)
                if backend == "local":
                    return self._rerank_local(query, documents, top_n)
            except RerankError as exc:
                last_error = exc
                continue
        raise RerankError(f"所有 rerank 后端失败：{last_error}")

    # --------------------------------------------------------------- backends
    def _rerank_dashscope(self, query: str, documents: list[str], top_n: int) -> list[tuple[int, float]]:
        payload = {
            "model": self._settings.rerank_model,
            "input": {
                "query": query,
                "documents": [str(document) for document in documents],
            },
            "parameters": {"return_documents": False, "top_n": top_n},
        }
        return self._http_rerank(
            f"{self._settings.rerank_base_url}/api/v1/services/rerank/text-rerank/text-rerank",
            headers={
                "Authorization": f"Bearer {self._settings.rerank_api_key}",
                "Content-Type": "application/json",
            },
            payload=payload,
            documents=documents,
            top_n=top_n,
            span_attrs={"gen_ai.system": "dashscope", "gen_ai.request.model": self._settings.rerank_model},
        )

    def _rerank_tei(self, query: str, documents: list[str], top_n: int) -> list[tuple[int, float]]:
        response = self._post(
            f"{self._settings.rerank_tei_url}/rerank",
            headers={"Content-Type": "application/json"},
            payload={"query": query, "texts": [str(document) for document in documents], "raw": False},
            span_attrs={"gen_ai.system": "tei", "gen_ai.request.model": "tei-reranker"},
        )
        try:
            body = response.json()
        except ValueError as exc:
            raise RerankError("tei 响应不是 JSON") from exc
        if not isinstance(body, list):
            raise RerankError("tei 响应缺少 results 数组")
        ranked: list[tuple[int, float]] = []
        for item in body:
            try:
                index = int(item["index"])
                score = float(item["score"])
            except (KeyError, TypeError, ValueError):
                continue
            if 0 <= index < len(documents):
                ranked.append((index, score))
        ranked.sort(key=lambda pair: pair[1], reverse=True)
        return ranked[:top_n]

    def _rerank_local(self, query: str, documents: list[str], top_n: int) -> list[tuple[int, float]]:
        if len(documents) > self._settings.rerank_local_max_docs:
            raise RerankError(
                f"本地精排候选 {len(documents)} 超过上限 {self._settings.rerank_local_max_docs}，回退 RRF"
            )
        tokenizer, session = self._load_local(self._settings.rerank_local_model_path)
        try:
            max_length = 512
            encoded = [
                tokenizer.encode(f"{query}</s>{document}", truncation=True, max_length=max_length).ids
                for document in documents
            ]
            max_len = max(len(ids) for ids in encoded)
            feeds = {
                "input_ids": [ids + [0] * (max_len - len(ids)) for ids in encoded],
                "attention_mask": [[1] * len(ids) + [0] * (max_len - len(ids)) for ids in encoded],
            }
            outputs = session.run(None, feeds)
            logits = outputs[0]
            scores = []
            for row in logits:
                value = float(row[0]) if hasattr(row, "__len__") else float(row)
                scores.append(1.0 / (1.0 + math.exp(-value)))
            ranked = sorted(enumerate(scores), key=lambda pair: pair[1], reverse=True)
            return ranked[:top_n]
        except RerankError:
            raise
        except Exception as exc:  # noqa: BLE001 - any local inference problem falls back
            raise RerankError(f"本地 rerank 失败：{type(exc).__name__}: {str(exc)[:140]}") from exc

    def _load_local(self, model_path) -> tuple:
        """Lazy-load (tokenizer, onnx session); cached per model path."""
        path = Path(model_path)
        key = str(path)
        cached = RerankProvider._LOCAL_CACHE.get(key)
        if cached is not None:
            return cached
        if not path.exists():
            raise RerankError(f"本地 rerank 模型不存在: {path}")
        try:
            from tokenizers import Tokenizer  # type: ignore
            import onnxruntime as ort  # type: ignore
        except ImportError as exc:
            raise RerankError(
                "本地 rerank 需要可选依赖（pip install -r requirements-rerank-local.txt）"
            ) from exc
        try:
            tokenizer = Tokenizer.from_file(str(path.parent / "tokenizer.json"))
            options = ort.SessionOptions()
            session = ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])
        except Exception as exc:  # noqa: BLE001
            raise RerankError(f"本地 rerank 模型加载失败：{type(exc).__name__}: {str(exc)[:140]}") from exc
        RerankProvider._LOCAL_CACHE[key] = (tokenizer, session)
        return tokenizer, session

    # ------------------------------------------------------------------ http
    def _post(self, url: str, headers: dict, payload: dict, span_attrs: dict):
        with tracing.span(
            self._settings,
            "app.rerank",
            {
                **span_attrs,
                "app.rerank.url": url.split("/api/")[0],
            },
        ) as span:
            try:
                response = httpx.post(url, headers=headers, json=payload, timeout=self._settings.rerank_timeout)
            except httpx.HTTPError as exc:
                if span is not None:
                    span.set_attribute("app.rerank.error", type(exc).__name__)
                raise RerankError(f"rerank 请求失败：{type(exc).__name__}: {str(exc)[:140]}") from exc
            if response.status_code >= 400:
                detail = response.text[:200].replace("\n", " ").strip()
                if span is not None:
                    span.set_attribute("app.rerank.error", f"http_{response.status_code}")
                raise RerankError(f"rerank 返回 {response.status_code}：{detail}")
            return response

    def _http_rerank(
        self, url: str, headers: dict, payload: dict, documents: list[str], top_n: int, span_attrs: dict
    ) -> list[tuple[int, float]]:
        span_attrs = {**span_attrs, "app.rerank.candidates": len(documents), "app.rerank.top_n": top_n}
        response = self._post(url, headers, payload, span_attrs)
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
        return ranked[:top_n]


def build_reranker(settings: Settings) -> RerankProvider:
    return RerankProvider(settings)
