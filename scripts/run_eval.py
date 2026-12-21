"""Retrieval evaluation over the bundled sample docs: hit@1, hit@k and MRR.

Examples:
    python scripts/run_eval.py
    python scripts/run_eval.py --top-k 3 --gate --min-hit1 0.85 --min-hitk 0.95 --min-mrr 0.90
"""
from __future__ import annotations

import argparse
import json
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
from app.query_service import effective_threshold, retrieve  # noqa: E402


def evaluate(settings: Settings, provider, vector_store, top_k: int = 3) -> dict:
    """Run the question set and return metrics plus per-question results."""
    questions = json.loads((APP_DIR / "eval" / "questions.json").read_text(encoding="utf-8"))
    hit1 = hitk = 0
    reciprocal_rank = 0.0
    results = []
    warnings: set[str] = set()
    for item in questions:
        result = retrieve(settings, provider, vector_store, item["question"], top_k=max(top_k, 5))
        hits = result["hits"]
        if result["warning"]:
            warnings.add(result["warning"])
        rank = next(
            (index for index, hit in enumerate(hits, start=1) if hit["filename"] == item["expected_source"]),
            None,
        )
        if rank == 1:
            hit1 += 1
        if rank is not None and rank <= top_k:
            hitk += 1
        if rank is not None:
            reciprocal_rank += 1.0 / rank
        results.append(
            {
                "question": item["question"],
                "expected_source": item["expected_source"],
                "rank": rank,
                "hits": hits,
            }
        )
    total = len(questions)
    return {
        "total": total,
        "top_k": top_k,
        "hit1": hit1 / total if total else 0.0,
        "hitk": hitk / total if total else 0.0,
        "mrr": reciprocal_rank / total if total else 0.0,
        "warnings": sorted(warnings),
        "results": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate hybrid retrieval on the bundled question set.")
    parser.add_argument("--top-k", type=int, default=3, help="cut-off for hit@k (default: 3)")
    parser.add_argument("--gate", action="store_true", help="exit 1 when metrics fall below thresholds")
    parser.add_argument("--min-hit1", type=float, default=0.85)
    parser.add_argument("--min-hitk", type=float, default=0.95)
    parser.add_argument("--min-mrr", type=float, default=0.90)
    args = parser.parse_args()

    settings = Settings.from_env()
    store.init_db(settings.db_path)
    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    ensure_index(settings, provider, vector_store)

    if not store.fetch_all_chunks(settings.db_path):
        for path in sorted((APP_DIR / "sample_docs").iterdir()):
            if path.suffix.lower() in SUPPORTED_EXTENSIONS:
                ingest_file(settings, path, provider=provider, vector_store=vector_store)

    chunks = store.fetch_all_chunks(settings.db_path)
    if not chunks:
        print("知识库为空，请先运行 scripts/seed_samples.py")
        if args.gate:
            sys.exit(1)
        return

    print(f"Embedding：{provider.name} / {provider.model} (dim={provider.dim})")
    print(f"Qdrant：{vector_store.mode} / {vector_store.collection} / {vector_store.count()} points")
    print(f"向量阈值：{effective_threshold(settings, provider)} | BM25 阈值：{settings.bm25_score_threshold}")
    print(f"语料：{len(chunks)} 个文本块；评测问题：{len(json.loads((APP_DIR / 'eval' / 'questions.json').read_text(encoding='utf-8')))} 条；cut-off={args.top_k}\n")

    report = evaluate(settings, provider, vector_store, top_k=args.top_k)
    for item in report["results"]:
        hits = item["hits"]
        top_hit = hits[0] if hits else None
        top_source = top_hit["filename"] if top_hit else "-"
        top_detail = (
            f"bm25={top_hit['bm25_score']:.2f}, vec={top_hit['vector_score']:.2f}" if top_hit else ""
        )
        mark = "PASS" if item["rank"] is not None and item["rank"] <= args.top_k else "FAIL"
        print(
            f"[{mark}] rank={item['rank'] or '-':<3} top={top_source:<30} {top_detail:<26} Q: {item['question']}"
        )

    total = report["total"]
    hit1 = int(round(report["hit1"] * total))
    hitk = int(round(report["hitk"] * total))
    print("\n结果：")
    print(f"  hit@1   = {hit1}/{total} ({report['hit1']:.1%})")
    print(f"  hit@{args.top_k}   = {hitk}/{total} ({report['hitk']:.1%})")
    print(f"  MRR     = {report['mrr']:.3f}")
    for warning in report["warnings"]:
        print(f"  [warning] {warning}")

    if args.gate:
        failures = []
        if report["hit1"] < args.min_hit1:
            failures.append(f"hit@1 {report['hit1']:.3f} < {args.min_hit1:.3f}")
        if report["hitk"] < args.min_hitk:
            failures.append(f"hit@{args.top_k} {report['hitk']:.3f} < {args.min_hitk:.3f}")
        if report["mrr"] < args.min_mrr:
            failures.append(f"MRR {report['mrr']:.3f} < {args.min_mrr:.3f}")
        if failures:
            print("GATE: FAIL - " + "; ".join(failures))
            sys.exit(1)
        print("GATE: PASS")


if __name__ == "__main__":
    main()
