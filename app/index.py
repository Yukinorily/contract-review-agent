"""Embedding-index lifecycle: signature tracking, automatic rebuild, Qdrant sync."""
from __future__ import annotations

import hashlib

from . import store
from .config import Settings
from .embeddings import EmbeddingError, EmbeddingProvider
from .vector_store import QdrantVectorStore, VectorStoreError

SIGNATURE_KEY = "embedding_signature"
DIM_KEY = "embedding_dim"
PAYLOAD_VERSION_KEY = "payload_version"
PAYLOAD_VERSION = "acl-v1"
EMBED_BATCH_SIZE = 64


def collection_for(settings: Settings, provider: EmbeddingProvider) -> str:
    """Collection name is tied to the embedding signature.

    Switching embedding model/dimension therefore writes to a fresh collection
    instead of recreating one with a different vector size (qdrant-client 1.20
    local mode has a bug when a collection is deleted and recreated with a
    different dimension under the same name). Old collections remain on disk
    and can be removed manually.
    """
    suffix = hashlib.sha256(provider.signature.encode("utf-8")).hexdigest()[:8]
    return f"{settings.qdrant_collection}__{suffix}"


def make_vector_store(settings: Settings, provider: EmbeddingProvider) -> QdrantVectorStore:
    return QdrantVectorStore(settings, collection=collection_for(settings, provider))


def chunk_payload(chunk: dict) -> dict:
    return {
        "doc_id": chunk["doc_id"],
        "chunk_index": int(chunk["chunk_index"]),
        "filename": chunk["filename"],
        "page": chunk.get("page"),
        "section": chunk.get("section"),
        "section_path": chunk.get("section_path") or "",
        "parent_id": chunk.get("parent_id"),
        "department": chunk.get("department") or "general",
        "classification": chunk.get("classification") or "internal",
    }


def rebuild_index(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    chunks: list[dict] | None = None,
) -> dict:
    """Re-embed every chunk from SQLite and recreate the Qdrant collection."""
    if chunks is None:
        chunks = store.fetch_all_chunks(settings.db_path)

    if not chunks:
        store.set_meta(settings.db_path, SIGNATURE_KEY, provider.signature)
        store.set_meta(settings.db_path, PAYLOAD_VERSION_KEY, PAYLOAD_VERSION)
        if provider.dim is not None:
            store.set_meta(settings.db_path, DIM_KEY, str(provider.dim))
        return {"rebuilt": True, "chunks": 0, "points": 0, "dim": provider.dim}

    vectors: list[list[float]] = []
    for start in range(0, len(chunks), EMBED_BATCH_SIZE):
        batch = chunks[start : start + EMBED_BATCH_SIZE]
        batch_vectors = provider.embed_documents([chunk["content"] for chunk in batch])
        if len(batch_vectors) != len(batch):
            raise EmbeddingError(
                f"Embedding 数量不匹配：请求 {len(batch)} 条，返回 {len(batch_vectors)} 条"
            )
        vectors.extend(batch_vectors)

    dimensions = {len(vector) for vector in vectors}
    if len(dimensions) != 1:
        raise EmbeddingError(f"Embedding 维度不一致：{sorted(dimensions)}")
    dim = dimensions.pop()

    if provider.dim is None:
        provider.dim = dim
    elif provider.dim != dim:
        raise EmbeddingError(f"Embedding 维度不一致：provider={provider.dim}, returned={dim}")

    vector_store.recreate_collection(dim)
    vector_store.upsert(
        [chunk["id"] for chunk in chunks],
        vectors,
        [chunk_payload(chunk) for chunk in chunks],
    )
    store.set_meta(settings.db_path, SIGNATURE_KEY, provider.signature)
    store.set_meta(settings.db_path, DIM_KEY, str(dim))
    store.set_meta(settings.db_path, PAYLOAD_VERSION_KEY, PAYLOAD_VERSION)
    return {
        "rebuilt": True,
        "chunks": len(chunks),
        "points": vector_store.count(),
        "dim": dim,
    }


def ensure_index(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    *,
    force_rebuild: bool = False,
) -> dict:
    """Make Qdrant consistent with SQLite and the active embedding provider.

    Rebuilds automatically when:
    - the embedding provider/model signature changed,
    - the Qdrant collection is missing,
    - Qdrant point count differs from SQLite chunk count.
    """
    store.init_db(settings.db_path)
    chunks = store.fetch_all_chunks(settings.db_path)
    signature = provider.signature
    stored_signature = store.get_meta(settings.db_path, SIGNATURE_KEY)
    stored_dim_raw = store.get_meta(settings.db_path, DIM_KEY)
    stored_dim = int(stored_dim_raw) if stored_dim_raw and stored_dim_raw.isdigit() else None

    if not chunks:
        stored_payload = store.get_meta(settings.db_path, PAYLOAD_VERSION_KEY)
        if stored_payload != PAYLOAD_VERSION:
            store.set_meta(settings.db_path, PAYLOAD_VERSION_KEY, PAYLOAD_VERSION)
        if stored_signature != signature:
            store.set_meta(settings.db_path, SIGNATURE_KEY, signature)
            if provider.dim is not None:
                store.set_meta(settings.db_path, DIM_KEY, str(provider.dim))
        elif stored_dim is not None and provider.dim is not None and stored_dim != provider.dim:
            store.set_meta(settings.db_path, SIGNATURE_KEY, signature)
            store.set_meta(settings.db_path, DIM_KEY, str(provider.dim))
        return {
            "rebuilt": False,
            "reason": "empty corpus",
            "chunks": 0,
            "points": vector_store.count(),
            "dim": provider.dim,
        }

    reason: str | None = None
    if force_rebuild:
        reason = "forced rebuild"
    elif stored_signature != signature:
        reason = f"embedding signature changed: {stored_signature or 'none'} -> {signature}"
    elif store.get_meta(settings.db_path, PAYLOAD_VERSION_KEY) != PAYLOAD_VERSION:
        reason = f"payload schema changed -> {PAYLOAD_VERSION} (ACL fields need re-sync)"
    else:
        collection_exists = vector_store.collection_exists()
        points = vector_store.count() if collection_exists else 0
        collection_dim = vector_store.collection_dim() if collection_exists else None
        if not collection_exists:
            reason = "Qdrant collection missing"
        elif points != len(chunks):
            reason = f"point count mismatch: qdrant={points}, sqlite={len(chunks)}"
        elif stored_dim is not None and collection_dim is not None and stored_dim != collection_dim:
            reason = f"collection dim mismatch: meta={stored_dim}, qdrant={collection_dim}"

    if reason:
        result = rebuild_index(settings, provider, vector_store, chunks)
        result["reason"] = reason
        return result

    if stored_dim is not None and provider.dim is None:
        provider.dim = stored_dim
    return {
        "rebuilt": False,
        "reason": "up-to-date",
        "chunks": len(chunks),
        "points": vector_store.count(),
        "dim": stored_dim or provider.dim,
    }


def index_status(settings: Settings, provider: EmbeddingProvider, vector_store: QdrantVectorStore) -> dict:
    return {
        "embedding_signature": store.get_meta(settings.db_path, SIGNATURE_KEY),
        "embedding_dim": store.get_meta(settings.db_path, DIM_KEY),
        "signature": provider.signature,
        "qdrant": vector_store.describe(),
    }
