"""Ingestion pipeline: validate -> parse -> chunk -> embed -> SQLite + Qdrant."""
from __future__ import annotations

import hashlib
import mimetypes
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import store
from .chunking import chunk_text
from .config import Settings
from .embeddings import EmbeddingError, build_embedding_provider
from .index import DIM_KEY, SIGNATURE_KEY, make_vector_store
from .parsers import SUPPORTED_EXTENSIONS, parse_document
from .text import tokenize
from .vector_store import QdrantVectorStore, VectorStoreError


def ingest_bytes(
    settings: Settings,
    filename: str,
    data: bytes,
    *,
    provider=None,
    vector_store: QdrantVectorStore | None = None,
    department: str = "general",
    classification: str = "internal",
    uploaded_by: str = "system",
) -> dict:
    filename = Path(filename or "unnamed").name
    department = (department or "general").strip().lower()
    classification = (classification or "internal").strip().lower()
    if classification not in {"public", "internal", "confidential"}:
        raise ValueError("文档密级只能是 public / internal / confidential")
    if not data:
        raise ValueError("文件为空")
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise ValueError(f"文件超过 {settings.max_upload_mb}MB 限制")
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        supported = "、".join(sorted(SUPPORTED_EXTENSIONS))
        raise ValueError(f"不支持的文件类型 {suffix or '(无扩展名)'}；当前支持：{supported}")

    digest = hashlib.sha256(data).hexdigest()
    existing = store.get_document_by_sha(settings.db_path, digest)
    if existing:
        return {"duplicate": True, "document": existing}

    provider = provider or build_embedding_provider(settings)
    vector_store = vector_store or make_vector_store(settings, provider)

    pages = parse_document(filename, data)
    drafts = []
    parents: list[dict] = []
    parent_counter = 0
    for page in pages:
        if settings.parent_retrieval and page.text.strip():
            # v1.5 small-to-big (LangChain ParentDocumentRetriever pattern):
            # children are cut FROM their parent so containment is guaranteed;
            # retrieval hits children, generation reads the parent.
            page_parents = chunk_text(
                page.text,
                page=page.page,
                section=page.section,
                section_path=page.section_path,
                chunk_size=settings.parent_chunk_size,
                overlap=settings.parent_overlap,
            )
            for page_parent in page_parents:
                parent_index = parent_counter
                parent_counter += 1
                parents.append(
                    {
                        "parent_index": parent_index,
                        "content": page_parent.text,
                        "page": page.page,
                        "section": page.section,
                        "section_path": page.section_path or "",
                        "char_count": len(page_parent.text),
                    }
                )
                for child in chunk_text(
                    page_parent.text,
                    page=page.page,
                    section=page.section,
                    section_path=page.section_path,
                    chunk_size=settings.chunk_size,
                    overlap=settings.chunk_overlap,
                ):
                    child.parent_index = parent_index
                    drafts.append(child)
        else:
            for child in chunk_text(
                page.text,
                page=page.page,
                section=page.section,
                section_path=page.section_path,
                chunk_size=settings.chunk_size,
                overlap=settings.chunk_overlap,
            ):
                drafts.append(child)
    if not drafts:
        raise ValueError("未切分出有效文本块")

    stats = store.corpus_stats(settings.db_path)
    stored_signature = store.get_meta(settings.db_path, SIGNATURE_KEY)
    if stats["chunks"] > 0 and stored_signature != provider.signature:
        raise RuntimeError(
            "当前索引使用的 Embedding 配置与已有数据不一致；"
            "请先运行 scripts/reindex.py，或重启服务自动重建索引"
        )

    # Embed before writing anything, so an embedding failure leaves no partial document.
    vectors = provider.embed_documents([draft.text for draft in drafts])
    if len(vectors) != len(drafts):
        raise EmbeddingError(f"Embedding 数量不匹配：文本块 {len(drafts)}，向量 {len(vectors)}")
    dimensions = {len(vector) for vector in vectors}
    if len(dimensions) != 1:
        raise EmbeddingError(f"Embedding 维度不一致：{sorted(dimensions)}")
    dim = dimensions.pop()
    if dim <= 0:
        raise EmbeddingError("Embedding 返回了空向量")
    if provider.dim is None:
        provider.dim = dim
    elif provider.dim != dim:
        raise EmbeddingError(f"Embedding 维度发生变化：期望 {provider.dim}，实际 {dim}")

    try:
        vector_store.ensure_collection(dim)
    except VectorStoreError:
        # An empty corpus may legitimately switch provider/dimension: recreate the collection.
        if stats["chunks"] == 0:
            vector_store.recreate_collection(dim)
        else:
            raise

    document = {
        "id": uuid.uuid4().hex[:12],
        "filename": filename,
        "mime": mimetypes.guess_type(filename)[0] or "application/octet-stream",
        "size_bytes": len(data),
        "sha256": digest,
        "num_chunks": len(drafts),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "department": department,
        "classification": classification,
        "uploaded_by": (uploaded_by or "system")[:60],
    }
    chunks = []
    for index, draft in enumerate(drafts):
        chunks.append(
            {
                "doc_id": document["id"],
                "chunk_index": index,
                "content": draft.text,
                "page": draft.page,
                "section": draft.section,
                "section_path": draft.section_path or "",
                "parent_index": getattr(draft, "parent_index", None),
                "char_count": len(draft.text),
                "tokens": tokenize(draft.text),
            }
        )

    try:
        chunk_ids, parent_ids_by_index = store.insert_document(settings.db_path, document, chunks, parents)
    except sqlite3.IntegrityError:
        existing = store.get_document_by_sha(settings.db_path, digest)
        if existing:
            return {"duplicate": True, "document": existing}
        raise

    payloads = [
        {
            "doc_id": document["id"],
            "chunk_index": index,
            "filename": document["filename"],
            "page": draft.page,
            "section": draft.section,
            "section_path": draft.section_path or "",
            "parent_id": parent_ids_by_index.get(getattr(draft, "parent_index", None)) if getattr(draft, "parent_index", None) is not None else None,
            "department": department,
            "classification": classification,
        }
        for index, draft in enumerate(drafts)
    ]
    try:
        vector_store.upsert(chunk_ids, vectors, payloads)
    except Exception:
        # Compensating rollback: keep SQLite and Qdrant consistent if Qdrant write fails.
        store.delete_document(settings.db_path, document["id"])
        raise

    store.set_meta(settings.db_path, SIGNATURE_KEY, provider.signature)
    store.set_meta(settings.db_path, DIM_KEY, str(dim))
    return {
        "duplicate": False,
        "document": document,
        "embedding": {
            "provider": provider.name,
            "model": provider.model,
            "dim": dim,
            "vectors": len(vectors),
        },
    }


def ingest_file(
    settings: Settings,
    path: Path,
    *,
    provider=None,
    vector_store: QdrantVectorStore | None = None,
    department: str = "general",
    classification: str = "internal",
    uploaded_by: str = "system",
) -> dict:
    return ingest_bytes(
        settings,
        path.name,
        path.read_bytes(),
        provider=provider,
        vector_store=vector_store,
        department=department,
        classification=classification,
        uploaded_by=uploaded_by,
    )
