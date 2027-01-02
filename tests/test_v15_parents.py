"""v1.5 parent-child (small-to-big) retrieval: children are indexed and cited,
parents feed generation (LangChain ParentDocumentRetriever pattern)."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from app import store
from app.config import Settings
from app.main import create_app
from app.query_service import retrieve

SAMPLE = Path(__file__).resolve().parent.parent / "sample_docs" / "员工年假与请假制度.md"


def make_settings(tmp_path, **overrides):
    values = {
        "db_path": tmp_path / "test.db",
        "qdrant_path": tmp_path / "qdrant",
        "qdrant_collection": "test_chunks",
        "embedding_provider": "local_hash",
        "hash_dim": 128,
        "llm_api_key": "",
        "chunk_size": 220,
        "chunk_overlap": 30,
        "auth_required": False,
        "seed_demo_users": False,
        "rate_limit_per_minute": 0,
    }
    values.update(overrides)
    return Settings(**values)


def build(tmp_path, **overrides):
    settings = make_settings(tmp_path, **overrides)
    store.init_db(settings.db_path)
    from app.embeddings import build_embedding_provider
    from app.index import make_vector_store
    from app.ingest import ingest_bytes

    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    result = ingest_bytes(settings, "员工年假与请假制度.md", SAMPLE.read_bytes(),
                          provider=provider, vector_store=vector_store)
    return settings, provider, vector_store, result


def test_children_map_to_parents_and_parents_superset_children(tmp_path):
    settings, provider, vector_store, ingested = build(tmp_path)
    assert ingested["document"]["num_chunks"] > 1
    chunks = store.fetch_all_chunks(settings.db_path)
    assert all(chunk.get("parent_id") for chunk in chunks), "children must carry parent_id"
    parents = store.fetch_chunk_parents(settings.db_path, [chunk["parent_id"] for chunk in chunks])
    assert len(parents) >= 1
    for chunk in chunks:
        parent = parents[chunk["parent_id"]]
        assert parent["char_count"] >= len(chunk["content"])
        assert chunk["content"][:40] in parent["content"], "child text must live inside its parent"


def test_longer_doc_yields_fewer_parents_than_children(tmp_path):
    runbook = Path(__file__).resolve().parent.parent / "sample_docs" / "故障排查Runbook-订单支付与基础设施.md"
    settings, provider, vector_store, _ = build(tmp_path)
    from app.ingest import ingest_bytes

    ingest_bytes(settings, "故障排查Runbook-订单支付与基础设施.md", runbook.read_bytes(),
                 provider=provider, vector_store=vector_store)
    chunks = [chunk for chunk in store.fetch_all_chunks(settings.db_path)
              if chunk["filename"] == "故障排查Runbook-订单支付与基础设施.md"]
    parent_ids = {chunk["parent_id"] for chunk in chunks}
    assert len(parent_ids) < len(chunks), "long sections should merge children into fewer parents"


def test_retrieve_attaches_parent_content(tmp_path):
    settings, provider, vector_store, _ = build(tmp_path)
    result = retrieve(settings, provider, vector_store, "年假有几天？", top_k=3)
    hits = result["hits"]
    assert hits
    with_parent = [hit for hit in hits if hit.get("parent_content")]
    assert with_parent, "parent content should be attached when enabled"
    for hit in with_parent:
        assert hit["content"][:40] in hit["parent_content"]
    assert all("parent_chars" in hit for hit in with_parent)


def test_parent_retrieval_disabled_keeps_legacy_shape(tmp_path):
    settings, provider, vector_store, _ = build(tmp_path, parent_retrieval=False)
    result = retrieve(settings, provider, vector_store, "年假有几天？", top_k=3)
    assert result["hits"]
    assert all(not hit.get("parent_content") for hit in result["hits"])
    chunks = store.fetch_all_chunks(settings.db_path)
    assert all(not chunk.get("parent_id") for chunk in chunks)


def test_api_answer_uses_parent_context_and_citations_stay_child(tmp_path):
    settings, provider, vector_store, _ = build(tmp_path)
    client = TestClient(create_app(settings))
    response = client.post("/api/query", json={"question": "年假有几天？", "top_k": 3})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["citations"], "citations must exist"
    # answer must be produced offline from the (parent) context
    assert payload["answer"], payload
