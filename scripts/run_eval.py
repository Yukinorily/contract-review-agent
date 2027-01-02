"""Retrieval evaluation over the bundled sample docs: hit@1, hit@k, MRR,
Recall@5, nDCG@10, p95 latency and refusal (no-evidence) cases.

Question sets (``eval/questions.json``):
- default (no ``kind``): answerable questions with a known ``expected_source``;
- ``kind == "refusal"``: topics that do NOT exist in the corpus. The correct
  behaviour is to retrieve no evidence (empty hits) so the answer layer declines
  instead of hallucinating. Refusal cases are excluded from ranking metrics.

Examples:
    python scripts/run_eval.py
    python scripts/run_eval.py --top-k 3 --gate --min-hit1 0.85 --min-hitk 0.95 --min-mrr 0.90
    python scripts/run_eval.py --rerank          # force-enable the reranker (needs API key)
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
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


def load_questions() -> list[dict]:
    return json.loads((APP_DIR / "eval" / "questions.json").read_text(encoding="utf-8"))


def _rank_of(hits: list[dict], expected_source: str | None) -> int | None:
    if not expected_source:
        return None
    return next(
        (index for index, hit in enumerate(hits, start=1) if hit["filename"] == expected_source),
        None,
    )


def evaluate(settings: Settings, provider, vector_store, top_k: int = 3) -> dict:
    """Run the question set and return metrics plus per-question results."""
    questions = load_questions()
    answerable = [item for item in questions if item.get("kind") != "refusal"]
    refusals = [item for item in questions if item.get("kind") == "refusal"]

    hit1 = hitk = recall5_count = 0
    reciprocal_rank = 0.0
    ndcg_sum = 0.0
    latencies: list[float] = []
    results = []
    warnings: set[str] = set()
    rerank_used = 0

    for item in answerable:
        started = time.perf_counter()
        result = retrieve(settings, provider, vector_store, item["question"], top_k=max(top_k, 5))
        latencies.append((time.perf_counter() - started) * 1000)
        hits = result["hits"]
        if result["warning"]:
            warnings.add(result["warning"])
        if (result.get("rerank") or {}).get("used"):
            rerank_used += 1
        rank = _rank_of(hits, item["expected_source"])
        if rank == 1:
            hit1 += 1
        if rank is not None and rank <= top_k:
            hitk += 1
        if rank is not None and rank <= 5:
            recall5_count += 1
        if rank is not None:
            reciprocal_rank += 1.0 / rank
        # Single relevant document => nDCG@10 == 1/log2(rank+1) when ranked, else 0.
        if rank is not None and rank <= 10:
            ndcg_sum += 1.0 / math.log2(rank + 1)
        results.append(
            {
                "question": item["question"],
                "expected_source": item["expected_source"],
                "kind": "answerable",
                "rank": rank,
                "hits": hits,
            }
        )

    refusal_ok = 0
    for item in refusals:
        started = time.perf_counter()
        result = retrieve(settings, provider, vector_store, item["question"], top_k=max(top_k, 5))
        latencies.append((time.perf_counter() - started) * 1000)
        if result["warning"]:
            warnings.add(result["warning"])
        if (result.get("rerank") or {}).get("used"):
            rerank_used += 1
        ok = not result["hits"]
        if ok:
            refusal_ok += 1
        results.append(
            {
                "question": item["question"],
                "expected_source": None,
                "kind": "refusal",
                "refusal_ok": ok,
                "hits": result["hits"],
            }
        )

    total = len(answerable)
    refusal_total = len(refusals)
    sorted_latencies = sorted(latencies) if latencies else [0.0]
    p95 = sorted_latencies[min(len(sorted_latencies) - 1, max(0, int(math.ceil(0.95 * len(sorted_latencies))) - 1))]
    return {
        "total": total,
        "refusal_total": refusal_total,
        "refusal_ok": refusal_ok,
        "top_k": top_k,
        "hit1": hit1 / total if total else 0.0,
        "hitk": hitk / total if total else 0.0,
        "recall5": recall5_count / total if total else 0.0,
        "ndcg10": ndcg_sum / total if total else 0.0,
        "mrr": reciprocal_rank / total if total else 0.0,
        "p95_latency_ms": round(p95, 1),
        "rerank_used": rerank_used,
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
    parser.add_argument("--min-recall5", type=float, default=0.0, help="gate on Recall@5 (0 = not enforced)")
    parser.add_argument("--min-ndcg10", type=float, default=0.0, help="gate on nDCG@10 (0 = not enforced)")
    parser.add_argument("--min-refusal", type=float, default=1.0, help="gate on refusal correctness rate")
    parser.add_argument("--max-p95-ms", type=float, default=0.0, help="gate on p95 retrieval latency in ms (0 = not enforced)")
    parser.add_argument("--rerank", action="store_true", help="force-enable the reranker for this run (needs APP_RERANK_API_KEY)")
    args = parser.parse_args()

    if args.rerank:
        os.environ["APP_RERANK_PROVIDER"] = "dashscope"
        os.environ.setdefault("APP_RERANK_CANDIDATE_K", "20")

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

    questions = load_questions()
    reranker_desc = f"{settings.rerank_provider}/{settings.rerank_model}" if settings.rerank_provider != "none" else "off"
    print(f"Embedding：{provider.name} / {provider.model} (dim={provider.dim})")
    print(f"Qdrant：{vector_store.mode} / {vector_store.collection} / {vector_store.count()} points")
    print(f"向量阈值：{effective_threshold(settings, provider)} | BM25 阈值：{settings.bm25_score_threshold} | rerank：{reranker_desc}")
    print(f"语料：{len(chunks)} 个文本块；评测问题：{len(questions)} 条（其中拒答 {sum(1 for q in questions if q.get('kind') == 'refusal')} 条）；cut-off={args.top_k}\n")

    report = evaluate(settings, provider, vector_store, top_k=args.top_k)
    for item in report["results"]:
        if item["kind"] == "refusal":
            mark = "PASS" if item["refusal_ok"] else "FAIL"
            print(f"[{mark}] refusal_ok={item['refusal_ok']} hits={len(item['hits']):<2} Q: {item['question']}")
            continue
        hits = item["hits"]
        top_hit = hits[0] if hits else None
        top_source = top_hit["filename"] if top_hit else "-"
        top_detail = (
            f"bm25={top_hit['bm25_score']:.2f}, vec={top_hit['vector_score']:.2f}, rr={top_hit.get('rerank_score')}"
            if top_hit
            else ""
        )
        mark = "PASS" if item["rank"] is not None and item["rank"] <= args.top_k else "FAIL"
        print(
            f"[{mark}] rank={item['rank'] or '-':<3} top={top_source:<30} {top_detail:<30} Q: {item['question']}"
        )

    total = report["total"]
    hit1 = int(round(report["hit1"] * total))
    hitk = int(round(report["hitk"] * total))
    print("\n结果：")
    print(f"  hit@1    = {hit1}/{total} ({report['hit1']:.1%})")
    print(f"  hit@{args.top_k}    = {hitk}/{total} ({report['hitk']:.1%})")
    print(f"  Recall@5 = {report['recall5']:.1%}")
    print(f"  nDCG@10  = {report['ndcg10']:.3f}")
    print(f"  MRR      = {report['mrr']:.3f}")
    print(f"  p95 延迟 = {report['p95_latency_ms']} ms（含 rerank 时为端到端检索+精排）")
    print(f"  拒答正确 = {report['refusal_ok']}/{report['refusal_total']}")
    print(f"  rerank 生效题数 = {report['rerank_used']}")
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
        if args.min_recall5 > 0 and report["recall5"] < args.min_recall5:
            failures.append(f"Recall@5 {report['recall5']:.3f} < {args.min_recall5:.3f}")
        if args.min_ndcg10 > 0 and report["ndcg10"] < args.min_ndcg10:
            failures.append(f"nDCG@10 {report['ndcg10']:.3f} < {args.min_ndcg10:.3f}")
        if report["refusal_total"] and report["refusal_ok"] / report["refusal_total"] < args.min_refusal:
            failures.append(
                f"拒答正确率 {report['refusal_ok']}/{report['refusal_total']} < {args.min_refusal:.2f}"
            )
        if args.max_p95_ms > 0 and report["p95_latency_ms"] > args.max_p95_ms:
            failures.append(f"p95 {report['p95_latency_ms']}ms > {args.max_p95_ms}ms")
        if failures:
            print("GATE: FAIL - " + "; ".join(failures))
            sys.exit(1)
        print("GATE: PASS")


if __name__ == "__main__":
    main()
