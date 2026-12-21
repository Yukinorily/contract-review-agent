from app.retrieval import bm25_scores, hybrid_search
from app.text import tokenize


def make_chunk(chunk_id, content, filename, section=None):
    return {
        "id": chunk_id,
        "doc_id": f"doc-{chunk_id}",
        "chunk_index": chunk_id,
        "content": content,
        "page": None,
        "section": section,
        "filename": filename,
        "tokens": tokenize(content),
    }


CHUNKS = [
    make_chunk(1, "员工每年享有 10 天带薪年假，需提前三天申请。", "leave.md", "年假天数"),
    make_chunk(2, "VPN 连不上时先检查 MFA 验证码，再重启客户端。", "vpn.md", "VPN 连接"),
    make_chunk(3, "生产变更必须关联变更单，并写明回滚方案。", "change.md", "变更审批"),
    make_chunk(4, "客户数据在服务终止后保留 90 天。", "data.md", "保留期限"),
]


def test_bm25_prefers_exact_term_match():
    scores = bm25_scores(tokenize("年假 几天"), [chunk["tokens"] for chunk in CHUNKS])
    assert scores[0] > max(scores[1:])


def test_bm25_threshold_filters_weak_lexical_hits():
    assert hybrid_search("年假 几天", CHUNKS, top_k=3, min_bm25_score=0.0)
    assert hybrid_search("年假 几天", CHUNKS, top_k=3, min_bm25_score=999) == []
    weak_query = hybrid_search("年假", CHUNKS, top_k=3, min_bm25_score=0.0)
    assert weak_query
    assert hybrid_search("年假", CHUNKS, top_k=3, min_bm25_score=999) == []


def test_hybrid_search_bm25_only_when_no_dense_scores():
    hits = hybrid_search("VPN 连不上怎么办", CHUNKS, top_k=2)
    assert hits and hits[0]["id"] == 2 and hits[0]["filename"] == "vpn.md"
    assert hits[0]["bm25_score"] > 0
    assert hits[0]["vector_score"] == 0.0
    assert 0 < hits[0]["rrf_score"] <= 1
    assert len(hits) <= 2


def test_hybrid_search_fuses_dense_scores_and_applies_threshold():
    hits = hybrid_search(
        "VPN 连不上怎么办", CHUNKS, top_k=2, dense_scores={2: 0.82, 3: 0.40}, min_vector_score=0.25
    )
    assert hits[0]["id"] == 2 and hits[0]["vector_score"] == 0.82
    assert any(hit["id"] == 3 for hit in hits)

    extra = CHUNKS + [make_chunk(5, "年度预算审批流程说明。", "finance.md")]
    dense_only = hybrid_search(
        "zzzz qqqq", extra, top_k=3, dense_scores={5: 0.6, 1: 0.1}, min_vector_score=0.25
    )
    assert [hit["id"] for hit in dense_only] == [5]
    assert dense_only[0]["vector_score"] == 0.6

    below_threshold = hybrid_search(
        "zzzz qqqq", extra, top_k=3, dense_scores={5: 0.2, 1: 0.1}, min_vector_score=0.25
    )
    assert below_threshold == []


def test_hybrid_search_empty_query_or_corpus():
    assert hybrid_search("？？？", CHUNKS) == []
    assert hybrid_search("", CHUNKS) == []
    assert hybrid_search("年假", []) == []
    assert hybrid_search("zzzz qqqq", CHUNKS, dense_scores={1: 0.1}, min_vector_score=0.25) == []
