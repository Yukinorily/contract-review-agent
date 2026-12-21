"""Qdrant vector store wrapper.

Two modes:
- local embedded (default): ``QdrantClient(path=...)``; no Docker/server needed.
  The local path is locked while open, so every operation opens and closes its own
  client under a process-level lock. Use a single uvicorn worker in this mode.
- remote server: set ``APP_QDRANT_URL`` (+ optional ``APP_QDRANT_API_KEY``);
  required for multi-worker / multi-process deployments.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Sequence

from .config import Settings


class VectorStoreError(RuntimeError):
    """Raised when Qdrant cannot be reached or an operation fails."""


class QdrantVectorStore:
    def __init__(self, settings: Settings, collection: str | None = None) -> None:
        self.url = settings.qdrant_url.strip()
        self.api_key = settings.qdrant_api_key.strip()
        self.path = Path(settings.qdrant_path)
        self.collection = collection or settings.qdrant_collection
        self.mode = "remote" if self.url else "local"
        self._local_lock = threading.Lock()
        if self.mode == "local":
            self.path.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ client
    def _new_client(self):
        try:
            from qdrant_client import QdrantClient
        except ImportError as exc:  # pragma: no cover - dependency is in requirements.txt
            raise VectorStoreError("缺少 qdrant-client 依赖，请先安装 requirements.txt") from exc
        try:
            if self.mode == "remote":
                return QdrantClient(
                    url=self.url,
                    api_key=self.api_key or None,
                    timeout=15,
                )
            return QdrantClient(path=str(self.path))
        except Exception as exc:  # noqa: BLE001
            raise VectorStoreError(f"无法连接 Qdrant（{self.mode}）：{type(exc).__name__}: {exc}") from exc

    def _run(self, action):
        """Execute ``action(client)`` and always close the client."""
        lock = self._local_lock if self.mode == "local" else None
        if lock is not None:
            lock.acquire()
        client = None
        try:
            client = self._new_client()
            return action(client)
        except VectorStoreError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise VectorStoreError(f"Qdrant 操作失败：{type(exc).__name__}: {str(exc)[:200]}") from exc
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass
            if lock is not None:
                lock.release()

    # --------------------------------------------------------------- collection
    def collection_exists(self) -> bool:
        def action(client):
            try:
                return bool(client.collection_exists(self.collection))
            except AttributeError:  # older qdrant-client
                return self.collection in {c.name for c in client.get_collections().collections}

        return self._run(action)

    def collection_dim(self) -> int | None:
        def action(client):
            if not client.collection_exists(self.collection):
                return None
            info = client.get_collection(self.collection)
            vectors = info.config.params.vectors
            return int(getattr(vectors, "size", 0)) or None

        return self._run(action)

    def ensure_collection(self, dim: int) -> bool:
        """Create the collection if missing; verify dimension otherwise."""
        if dim <= 0:
            raise VectorStoreError(f"非法向量维度：{dim}")

        def action(client):
            from qdrant_client.models import Distance, VectorParams

            exists = client.collection_exists(self.collection)
            if exists:
                info = client.get_collection(self.collection)
                existing_dim = int(getattr(info.config.params.vectors, "size", 0))
                if existing_dim and existing_dim != dim:
                    raise VectorStoreError(
                        f"Qdrant collection「{self.collection}」维度为 {existing_dim}，"
                        f"与当前 Embedding 维度 {dim} 不一致；请运行 scripts/reindex.py 重建索引"
                    )
                return False
            client.create_collection(
                collection_name=self.collection,
                vectors_config=VectorParams(size=dim, distance=Distance.COSINE),
            )
            return True

        return self._run(action)

    def recreate_collection(self, dim: int) -> None:
        def action(client):
            from qdrant_client.models import Distance, VectorParams

            if client.collection_exists(self.collection):
                client.delete_collection(self.collection)
            client.create_collection(
                collection_name=self.collection,
                vectors_config=VectorParams(size=dim, distance=Distance.COSINE),
            )

        self._run(action)

    # ------------------------------------------------------------------ points
    def upsert(self, chunk_ids: Sequence[int], vectors: Sequence[Sequence[float]], payloads: Sequence[dict]) -> None:
        if not chunk_ids:
            return
        if not (len(chunk_ids) == len(vectors) == len(payloads)):
            raise VectorStoreError("upsert 参数长度不一致")
        try:
            from qdrant_client.models import PointStruct
        except ImportError as exc:  # pragma: no cover
            raise VectorStoreError("缺少 qdrant-client 依赖") from exc

        def action(client):
            points = [
                PointStruct(id=int(chunk_id), vector=[float(x) for x in vector], payload=payload)
                for chunk_id, vector, payload in zip(chunk_ids, vectors, payloads)
            ]
            for start in range(0, len(points), 128):
                client.upsert(
                    collection_name=self.collection,
                    points=points[start : start + 128],
                    wait=True,
                )

        self._run(action)

    def delete_document(self, doc_id: str) -> None:
        def action(client):
            from qdrant_client.models import FieldCondition, Filter, FilterSelector, MatchValue

            if not client.collection_exists(self.collection):
                return
            client.delete(
                collection_name=self.collection,
                points_selector=FilterSelector(
                    filter=Filter(must=[FieldCondition(key="doc_id", match=MatchValue(value=doc_id))])
                ),
                wait=True,
            )

        self._run(action)

    def search(
        self,
        vector: Sequence[float],
        limit: int,
        *,
        allowed_departments: Sequence[str] | None = None,
        allowed_classifications: Sequence[str] | None = None,
    ) -> list[tuple[int, float]]:
        """Return (chunk_id, cosine_score) ordered by similarity.

        ACL filters are applied inside Qdrant (payload filter) so restricted
        chunks never enter the candidate set.
        """
        if limit <= 0:
            return []
        if allowed_departments is not None and not allowed_departments:
            return []
        if allowed_classifications is not None and not allowed_classifications:
            return []
        query_vector = [float(x) for x in vector]

        def build_filter():
            from qdrant_client.models import FieldCondition, Filter, MatchAny

            must = []
            if allowed_departments is not None:
                must.append(
                    FieldCondition(key="department", match=MatchAny(any=list(allowed_departments)))
                )
            if allowed_classifications is not None:
                must.append(
                    FieldCondition(
                        key="classification", match=MatchAny(any=list(allowed_classifications))
                    )
                )
            return Filter(must=must) if must else None

        def action(client):
            if not client.collection_exists(self.collection):
                return []
            query_filter = build_filter()
            if hasattr(client, "query_points"):
                response = client.query_points(
                    collection_name=self.collection,
                    query=query_vector,
                    limit=limit,
                    with_payload=False,
                    query_filter=query_filter,
                )
                points = response.points
            else:  # pragma: no cover - older qdrant-client
                points = client.search(
                    collection_name=self.collection,
                    query_vector=query_vector,
                    limit=limit,
                    with_payload=False,
                    query_filter=query_filter,
                )
            return [(int(point.id), float(point.score)) for point in points]

        return self._run(action)

    def count(self) -> int:
        def action(client):
            if not client.collection_exists(self.collection):
                return 0
            return int(client.count(collection_name=self.collection, exact=True).count)

        return self._run(action)

    def describe(self) -> dict:
        info = {
            "type": "qdrant",
            "mode": self.mode,
            "collection": self.collection,
        }
        if self.mode == "remote":
            info["url"] = self.url
        else:
            info["path"] = str(self.path)
        try:
            info["points"] = self.count()
            info["dim"] = self.collection_dim()
        except VectorStoreError as exc:
            info["error"] = str(exc)
        return info
