"""Rebuild the embedding index (SQLite chunks -> embeddings -> Qdrant).

Run this after changing APP_EMBEDDING_* / switching between local_hash and a real
embedding service. The FastAPI app also does this automatically on startup when
it detects a signature or point-count mismatch.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_DIR))

from app import store  # noqa: E402
from app.config import Settings  # noqa: E402
from app.embeddings import build_embedding_provider  # noqa: E402
from app.index import ensure_index, index_status, make_vector_store  # noqa: E402


def main() -> None:
    settings = Settings.from_env()
    store.init_db(settings.db_path)
    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)

    print(f"Embedding：{provider.name} / {provider.model}")
    print(f"Qdrant：{vector_store.mode} / {settings.qdrant_collection}")
    result = ensure_index(settings, provider, vector_store, force_rebuild=True)
    print("重建结果：", json.dumps(result, ensure_ascii=False))
    print("索引状态：", json.dumps(index_status(settings, provider, vector_store), ensure_ascii=False))


if __name__ == "__main__":
    main()
