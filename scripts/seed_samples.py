"""Seed the bundled sample documents into SQLite + Qdrant using the active embedding provider."""
from __future__ import annotations

import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_DIR))

from app import store  # noqa: E402
from app.config import Settings  # noqa: E402
from app.embeddings import build_embedding_provider  # noqa: E402
from app.index import ensure_index, make_vector_store  # noqa: E402
from app.ingest import ingest_file  # noqa: E402
from app.parsers import SUPPORTED_EXTENSIONS  # noqa: E402


def main() -> None:
    settings = Settings.from_env()
    store.init_db(settings.db_path)
    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    startup = ensure_index(settings, provider, vector_store)

    print(f"数据库：{settings.db_path}")
    print(f"Embedding：{provider.name} / {provider.model}")
    print(f"Qdrant：{vector_store.mode} / collection={vector_store.collection}")
    print(f"启动索引检查：{startup}")

    sample_dir = APP_DIR / "sample_docs"
    paths = sorted(p for p in sample_dir.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_EXTENSIONS)
    if not paths:
        print(f"未找到样例文档：{sample_dir}")
        return
    for path in paths:
        try:
            outcome = ingest_file(settings, path, provider=provider, vector_store=vector_store)
            if outcome["duplicate"]:
                print(f"[跳过] {path.name} 已存在（id={outcome['document']['id']}）")
            else:
                emb = outcome.get("embedding", {})
                print(
                    f"[入库] {path.name} -> {outcome['document']['num_chunks']} 个文本块"
                    f"（id={outcome['document']['id']}, dim={emb.get('dim')}）"
                )
        except Exception as exc:  # noqa: BLE001 - keep seeding the remaining files
            print(f"[失败] {path.name}: {type(exc).__name__}: {exc}")
    print("当前语料：", store.corpus_stats(settings.db_path), "| Qdrant points:", vector_store.count())


if __name__ == "__main__":
    main()
