"""Embedding providers.

- ``LocalHashEmbedding``: offline, deterministic hashed char-ngram / word TF vectors.
  A lexical vector, NOT a semantic model — kept as a zero-dependency fallback.
- ``OpenAICompatibleEmbedding``: real dense embeddings via ``POST {base_url}/embeddings``
  (OpenAI, or any provider exposing an OpenAI-compatible embeddings endpoint).
"""
from __future__ import annotations

import hashlib
import math
from collections import Counter
from typing import Sequence

import httpx

from .config import Settings
from .text import tokenize


class EmbeddingError(RuntimeError):
    """Raised when an embedding provider is misconfigured or its API call fails."""


class EmbeddingProvider:
    name: str = "base"
    model: str = ""
    dim: int | None = None

    @property
    def signature(self) -> str:
        return f"{self.name}:{self.model}"

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        raise NotImplementedError

    def embed_query(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]


class LocalHashEmbedding(EmbeddingProvider):
    """Hashed term-frequency vectors, L2-normalized. Offline fallback only."""

    name = "local_hash"

    def __init__(self, dim: int = 4096) -> None:
        self.dim = int(dim)
        self.model = f"hashed-char-ngram-{self.dim}"

    def _embed_one(self, text: str) -> list[float]:
        vector = [0.0] * self.dim
        tokens = tokenize(text)
        if not tokens:
            return vector
        buckets: dict[int, float] = {}
        for token, count in Counter(tokens).items():
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=4).digest()
            bucket = int.from_bytes(digest, "big") % self.dim
            buckets[bucket] = buckets.get(bucket, 0.0) + 1.0 + math.log(count)
        norm = math.sqrt(sum(weight * weight for weight in buckets.values()))
        if norm == 0:
            return vector
        for bucket, weight in buckets.items():
            vector[bucket] = round(weight / norm, 6)
        return vector

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._embed_one(text) for text in texts]


class OpenAICompatibleEmbedding(EmbeddingProvider):
    """Dense embeddings from an OpenAI-compatible ``/embeddings`` endpoint."""

    name = "openai_compatible"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        timeout: float = 30.0,
        batch_size: int = 32,
        dimensions: int | None = None,
    ) -> None:
        if not api_key.strip():
            raise EmbeddingError(
                "已选择 openai_compatible Embedding，但缺少 API Key（APP_EMBEDDING_API_KEY）"
            )
        if not base_url.strip():
            raise EmbeddingError("缺少 Embedding 服务地址（APP_EMBEDDING_BASE_URL）")
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key.strip()
        self.model = model.strip()
        self.timeout = float(timeout)
        self.batch_size = max(1, int(batch_size))
        self.request_dimensions = int(dimensions) if dimensions else None
        self.dim = None

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        texts = list(texts)
        if not texts:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            batch = texts[start : start + self.batch_size]
            vectors.extend(self._request(batch))
        return vectors

    def _request(self, texts: list[str]) -> list[list[float]]:
        payload: dict = {"model": self.model, "input": texts, "encoding_format": "float"}
        if self.request_dimensions:
            payload["dimensions"] = self.request_dimensions
        try:
            response = httpx.post(
                f"{self.base_url}/embeddings",
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise EmbeddingError(
                f"Embedding 请求失败：{type(exc).__name__}: {str(exc)[:140]}"
            ) from exc

        if response.status_code >= 400:
            detail = response.text[:200].replace("\n", " ").strip()
            raise EmbeddingError(f"Embedding 服务返回 {response.status_code}：{detail}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise EmbeddingError("Embedding 服务返回了非 JSON 内容") from exc

        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list) or len(data) != len(texts):
            returned = len(data) if isinstance(data, list) else "无效"
            raise EmbeddingError(
                f"Embedding 响应条数不匹配：请求 {len(texts)} 条，返回 {returned} 条"
            )
        try:
            ordered = sorted(data, key=lambda item: int(item.get("index", 0)))
        except (AttributeError, TypeError, ValueError) as exc:
            raise EmbeddingError("Embedding 响应格式异常：缺少 index") from exc

        vectors: list[list[float]] = []
        for item in ordered:
            embedding = item.get("embedding") if isinstance(item, dict) else None
            if not isinstance(embedding, list) or not embedding:
                raise EmbeddingError("Embedding 响应缺少向量")
            try:
                vectors.append([float(value) for value in embedding])
            except (TypeError, ValueError) as exc:
                raise EmbeddingError("Embedding 向量包含非数值元素") from exc

        dimensions = {len(vector) for vector in vectors}
        if len(dimensions) != 1:
            raise EmbeddingError(f"Embedding 响应维度不一致：{sorted(dimensions)}")
        dim = dimensions.pop()
        if self.dim is None:
            self.dim = dim
        elif self.dim != dim:
            raise EmbeddingError(f"Embedding 维度发生变化：期望 {self.dim}，实际 {dim}")
        return vectors


def build_embedding_provider(settings: Settings) -> EmbeddingProvider:
    choice = settings.resolved_embedding_provider()
    if choice == "local_hash":
        return LocalHashEmbedding(dim=settings.hash_dim)
    if choice in {"openai_compatible", "openai"}:
        return OpenAICompatibleEmbedding(
            base_url=settings.embedding_base_url,
            api_key=settings.embedding_api_key,
            model=settings.embedding_model,
            timeout=settings.embedding_timeout,
            batch_size=settings.embedding_batch_size,
            dimensions=settings.embedding_dimensions,
        )
    raise EmbeddingError(
        "未知的 APP_EMBEDDING_PROVIDER："
        f"{settings.embedding_provider}（可选 auto / local_hash / openai_compatible）"
    )


def default_vector_threshold(provider_name: str) -> float:
    """Cosine threshold before dense candidates enter RRF fusion."""
    return 0.08 if provider_name == "local_hash" else 0.25
