from fastapi.testclient import TestClient

from app.config import Settings
from app.embeddings import EmbeddingError
from app.main import create_app


def make_settings(tmp_path, **overrides):
    values = {
        "db_path": tmp_path / "test.db",
        "qdrant_path": tmp_path / "qdrant",
        "qdrant_collection": "test_chunks",
        "embedding_provider": "local_hash",
        "hash_dim": 256,
        "llm_api_key": "",
        "chunk_size": 300,
        "chunk_overlap": 40,
        "auth_required": False,
        "seed_demo_users": False,
    }
    values.update(overrides)
    return Settings(**values)


def make_client(tmp_path, **overrides):
    return TestClient(create_app(make_settings(tmp_path, **overrides)))


def upload(client, name, content, mime="text/markdown"):
    return client.post("/api/documents", files=[("files", (name, content, mime))])


def test_upload_query_delete_flow(tmp_path):
    client = make_client(tmp_path)
    health = client.get("/api/health").json()
    assert health["corpus"] == {"documents": 0, "chunks": 0}
    assert health["embedding"]["provider"] == "local_hash"
    assert health["vector_store"]["type"] == "qdrant"
    assert health["vector_store"]["points"] == 0

    content = (
        "# 年假制度\n\n员工每年享有 10 天带薪年假。\n\n"
        "## 申请流程\n\n提前 3 个工作日在 HR 系统提交申请，由直属主管审批。\n"
    ).encode("utf-8")
    response = upload(client, "policy.md", content)
    assert response.status_code == 200
    result = response.json()["results"][0]
    assert result["ok"] is True and result["duplicate"] is False
    assert result["embedding"]["provider"] == "local_hash" and result["embedding"]["dim"] == 256
    doc = result["document"]
    assert doc["filename"] == "policy.md" and doc["num_chunks"] >= 1

    duplicate = upload(client, "policy-copy.md", content).json()["results"][0]
    assert duplicate["ok"] is True and duplicate["duplicate"] is True
    assert duplicate["document"]["id"] == doc["id"]

    listed = client.get("/api/documents").json()["documents"]
    assert len(listed) == 1
    health = client.get("/api/health").json()
    assert health["corpus"]["chunks"] == doc["num_chunks"]
    assert health["vector_store"]["points"] == doc["num_chunks"]
    assert health["embedding"]["dim"] == 256

    answer = client.post("/api/query", json={"question": "年假有几天？"}).json()
    assert answer["mode"] == "offline_extractive"
    assert answer["citations"], "should return at least one citation"
    assert answer["citations"][0]["filename"] == "policy.md"
    assert "10 天" in answer["answer"]
    assert "[1]" in answer["answer"]
    assert "vector_score" in answer["citations"][0]
    assert answer["retrieval"]["embedding_provider"] == "local_hash"
    assert answer["latency_ms"] >= 0

    no_answer = client.post("/api/query", json={"question": "？？？"}).json()
    assert no_answer["mode"] == "no_answer" and no_answer["citations"] == []

    deleted = client.delete(f"/api/documents/{doc['id']}")
    assert deleted.status_code == 200
    assert client.get("/api/documents").json()["documents"] == []
    health = client.get("/api/health").json()
    assert health["corpus"]["chunks"] == 0 and health["vector_store"]["points"] == 0
    empty_answer = client.post("/api/query", json={"question": "年假有几天？"}).json()
    assert empty_answer["mode"] == "no_documents"


def test_upload_validation_and_top_k(tmp_path):
    client = make_client(tmp_path)

    bad_type = upload(client, "malware.exe", b"nope", "application/octet-stream").json()["results"][0]
    assert bad_type["ok"] is False and "不支持的文件类型" in bad_type["error"]

    empty = upload(client, "empty.txt", b"", "text/plain").json()["results"][0]
    assert empty["ok"] is False and "文件为空" in empty["error"]

    empty_md = upload(client, "blank.md", b"   \n\n", "text/markdown").json()["results"][0]
    assert empty_md["ok"] is False and "未从文档中解析出文本" in empty_md["error"]

    content = "第一段说明 VPN 连接问题。\n\n第二段说明代码仓库权限审批。\n\n第三段说明生产变更审批。".encode("utf-8")
    upload(client, "guide.txt", content, "text/plain")
    answer = client.post("/api/query", json={"question": "VPN 连不上怎么办", "top_k": 2}).json()
    assert answer["top_k"] == 2
    assert len(answer["citations"]) <= 2
    assert answer["citations"][0]["filename"] == "guide.txt"
    assert client.delete("/api/documents/does-not-exist").status_code == 404


def test_index_rebuilds_when_embedding_signature_changes(tmp_path):
    first = make_client(tmp_path, hash_dim=128)
    content = "# 年假制度\n\n员工每年享有 10 天带薪年假，需提前三天申请。".encode("utf-8")
    assert upload(first, "annual.md", content).json()["results"][0]["ok"] is True
    assert first.get("/api/health").json()["embedding"]["dim"] == 128

    second = make_client(tmp_path, hash_dim=64)
    health = second.get("/api/health").json()
    assert health["embedding"]["dim"] == 64
    assert health["index"]["startup"]["rebuilt"] is True
    assert "embedding signature changed" in health["index"]["startup"]["reason"]
    assert health["vector_store"]["points"] == health["corpus"]["chunks"] == 1

    answer = second.post("/api/query", json={"question": "年假有几天？"}).json()
    assert answer["mode"] == "offline_extractive"
    assert answer["citations"][0]["filename"] == "annual.md"


def test_query_degrades_to_bm25_when_embedding_fails(tmp_path):
    client = make_client(tmp_path)
    content = "# VPN 指南\n\nVPN 连不上时先检查 MFA 验证码，再重启客户端。".encode("utf-8")
    assert upload(client, "vpn.md", content).json()["results"][0]["ok"] is True

    provider = client.app.state.provider

    def broken_embed_query(text):
        raise EmbeddingError("模拟 Embedding 服务不可用")

    provider.embed_query = broken_embed_query  # type: ignore[method-assign]
    answer = client.post("/api/query", json={"question": "VPN 连不上怎么办"}).json()
    assert answer["mode"] == "offline_extractive"
    assert answer["citations"], "BM25 fallback should still return hits"
    assert "向量检索不可用" in answer["warning"]
    assert answer["retrieval"]["vector_candidates"] == 0
