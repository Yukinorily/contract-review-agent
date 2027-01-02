"""Hybrid retrieval: BM25 + dense vector scores (from Qdrant) fused with RRF."""
from __future__ import annotations

import math
from collections import Counter, defaultdict

from .text import tokenize


def bm25_scores(
    query_tokens: list[str],
    documents: list[list[str]],
    k1: float = 1.5,
    b: float = 0.75,
) -> list[float]:
    if not query_tokens or not documents:
        return [0.0] * len(documents)
    total_docs = len(documents)
    doc_lengths = [len(tokens) for tokens in documents]
    avg_length = sum(doc_lengths) / total_docs if total_docs else 0.0
    if avg_length == 0:
        return [0.0] * total_docs

    query_terms = set(query_tokens)
    doc_freq: Counter[str] = Counter()
    for tokens in documents:
        for term in query_terms.intersection(tokens):
            doc_freq[term] += 1

    idf = {
        term: math.log(1.0 + (total_docs - doc_freq[term] + 0.5) / (doc_freq[term] + 0.5))
        for term in query_terms
    }

    scores: list[float] = []
    for tokens, length in zip(documents, doc_lengths):
        counts = Counter(tokens)
        score = 0.0
        for term in query_terms:
            tf = counts.get(term, 0)
            if tf == 0:
                continue
            denominator = tf + k1 * (1.0 - b + b * length / avg_length)
            score += idf[term] * (tf * (k1 + 1.0)) / denominator
        scores.append(score)
    return scores


def hybrid_search(
    query: str,
    chunks: list[dict],
    top_k: int = 5,
    *,
    dense_scores: dict[int, float] | None = None,
    min_vector_score: float = 0.08,
    min_bm25_score: float = 0.0,
    rrf_k: int = 60,
) -> list[dict]:
    """Fuse BM25 ranking with dense-vector ranking (Qdrant cosine scores).

    ``dense_scores`` maps chunk_id -> cosine similarity. Dense hits below
    ``min_vector_score`` and BM25 hits below ``min_bm25_score`` are ignored,
    so weak matches on either channel do not force an answer.
    """
    query_tokens = tokenize(query)
    if not query_tokens or not chunks:
        return []

    # Section headings / breadcrumbs are strong relevance signals for enterprise docs.
    bm25_documents = [
        chunk["tokens"]
        + tokenize(chunk.get("section") or "") * 2
        + tokenize(chunk.get("section_path") or "")
        for chunk in chunks
    ]
    bm25 = bm25_scores(query_tokens, bm25_documents)

    dense_scores = dense_scores or {}
    vector_scores = [float(dense_scores.get(int(chunk["id"]), 0.0)) for chunk in chunks]

    bm25_ranking = sorted(
        (
            index
            for index, score in enumerate(bm25)
            if score > 0 and score >= min_bm25_score
        ),
        key=lambda index: bm25[index],
        reverse=True,
    )
    vector_ranking = sorted(
        (
            index
            for index, score in enumerate(vector_scores)
            if score > 0 and score >= min_vector_score
        ),
        key=lambda index: vector_scores[index],
        reverse=True,
    )

    fused: dict[int, float] = defaultdict(float)
    for ranking in (bm25_ranking, vector_ranking):
        for rank, index in enumerate(ranking, start=1):
            fused[index] += 1.0 / (rrf_k + rank)

    ordered = sorted(fused.items(), key=lambda item: item[1], reverse=True)[:top_k]
    results: list[dict] = []
    for index, rrf_score in ordered:
        item = dict(chunks[index])
        item["bm25_score"] = round(bm25[index], 4)
        item["vector_score"] = round(vector_scores[index], 4)
        item["rrf_score"] = round(rrf_score, 6)
        results.append(item)
    return results
