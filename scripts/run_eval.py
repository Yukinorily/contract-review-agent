"""Retrieval evaluation over the bundled sample docs: hit@1, hit@3 and MRR."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

MVP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MVP_DIR))

from app import store  # noqa: E402
from app.config import Settings  # noqa: E402
from app.embeddings import build_embedding_provider  # noqa: E402
from app.index import ensure_index, make_vector_store  # noqa: E402
from app.ingest import ingest_file  # noqa: E402
from app.parsers import SUPPORTED_EXTENSIONS  # noqa: E402
from app.query_service import effective_threshold, retrieve  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate hybrid retrieval on the bundled question set.")
    parser.add_argument("--top-k", type=int, default=3, help="cut-off for hit@k (default: 3)")
    args = parser.parse_args()

    settings = Settings.from_env()
    store.init_db(settings.db_path)
    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    ensure_index(settings, provider, vector_store)

    if not store.fetch_all_chunks(settings.db_path):
        for path in sorted((MVP_DIR / "sample_docs").iterdir()):
            if path.suffix.lower() in SUPPORTED_EXTENSIONS:
                ingest_file(settings, path, provider=provider, vector_store=vector_store)

    questions = json.loads((MVP_DIR / "eval" / "questions.json").read_text(encoding="utf-8"))
    chunks = store.fetch_all_chunks(settings.db_path)
    if not chunks:
        print("知识库为空，请先运行 scripts/seed_samples.py")
        return

    print(f"Embedding：{provider.name} / {provider.model} (dim={provider.dim})")
    print(f"Qdrant：{vector_store.mode} / {vector_store.collection} / {vector_store.count()} points")
    print(f"向量阈值：{effective_threshold(settings, provider)} | BM25 阈值：{settings.bm25_score_threshold}")
    print(f"语料：{len(chunks)} 个文本块；评测问题：{len(questions)} 条；cut-off={args.top_k}\n")

    hit1 = hitk = 0
    mrr = 0.0
    warnings: set[str] = set()
    for item in questions:
        result = retrieve(settings, provider, vector_store, item["question"], top_k=max(args.top_k, 5))
        hits = result["hits"]
        if result["warning"]:
            warnings.add(result["warning"])
        rank = next(
            (index for index, hit in enumerate(hits, start=1) if hit["filename"] == item["expected_source"]),
            None,
        )
        if rank == 1:
            hit1 += 1
        if rank is not None and rank <= args.top_k:
            hitk += 1
        if rank is not None:
            mrr += 1.0 / rank
        top_hit = hits[0] if hits else None
        top_source = top_hit["filename"] if top_hit else "-"
        top_detail = (
            f"bm25={top_hit['bm25_score']:.2f}, vec={top_hit['vector_score']:.2f}" if top_hit else ""
        )
        mark = "PASS" if rank is not None and rank <= args.top_k else "FAIL"
        print(f"[{mark}] rank={rank or '-':<3} top={top_source:<30} {top_detail:<26} Q: {item['question']}")

    total = len(questions)
    print("\n结果：")
    print(f"  hit@1   = {hit1}/{total} ({hit1 / total:.1%})")
    print(f"  hit@{args.top_k}   = {hitk}/{total} ({hitk / total:.1%})")
    print(f"  MRR     = {mrr / total:.3f}")
    for warning in sorted(warnings):
        print(f"  [warning] {warning}")


if __name__ == "__main__":
    main()
