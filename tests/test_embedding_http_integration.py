"""End-to-end test of the openai_compatible embedding path over real HTTP + Qdrant.

A tiny local stub server implements POST /v1/embeddings with deterministic
character-bigram vectors. It validates the HTTP request/response plumbing, not
the semantic quality of any real embedding model.
"""
from __future__ import annotations

import hashlib
import json
import math
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.text import tokenize

STUB_DIM = 64
STUB_PORT = 0


def _stub_vector(text: str) -> list[float]:
    buckets: dict[int, float] = {}
    for token in tokenize(text):
        digest = hashlib.blake2b(token.encode("utf-8"), digest_size=4).digest()
        bucket = int.from_bytes(digest, "big") % STUB_DIM
        buckets[bucket] = buckets.get(bucket, 0.0) + 1.0
    norm = math.sqrt(sum(value * value for value in buckets.values())) or 1.0
    vector = [0.0] * STUB_DIM
    for bucket, weight in buckets.items():
        vector[bucket] = weight / norm
    return vector


class StubEmbeddingHandler(BaseHTTPRequestHandler):
    requests: list[dict] = []

    def do_POST(self):  # noqa: N802 - stdlib naming
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        type(self).requests.append(
            {"path": self.path, "auth": self.headers.get("Authorization"), "body": body}
        )
        texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
        payload = {
            "object": "list",
            "model": body.get("model"),
            "data": [
                {"object": "embedding", "index": index, "embedding": _stub_vector(text)}
                for index, text in enumerate(texts)
            ],
        }
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format, *args):  # noqa: A002 - silence test output
        return


def test_openai_compatible_embedding_end_to_end_with_qdrant(tmp_path):
    StubEmbeddingHandler.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), StubEmbeddingHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        settings = Settings(
            db_path=tmp_path / "test.db",
            qdrant_path=tmp_path / "qdrant",
            qdrant_collection="test_chunks",
            embedding_provider="openai_compatible",
            embedding_base_url=f"http://127.0.0.1:{port}/v1",
            embedding_api_key="sk-stub",
            embedding_model="stub-embedding",
            vector_score_threshold=0.05,
            llm_api_key="",
            chunk_size=300,
            chunk_overlap=40,
            auth_required=False,
            seed_demo_users=False,
        )
        client = TestClient(create_app(settings))

        content = "# 年假制度\n\n员工每年享有 10 天带薪年假，需提前三天申请。".encode("utf-8")
        result = client.post(
            "/api/documents", files=[("files", ("annual.md", content, "text/markdown"))]
        ).json()["results"][0]
        assert result["ok"] is True
        assert result["embedding"]["provider"] == "openai_compatible"
        assert result["embedding"]["model"] == "stub-embedding"
        assert result["embedding"]["dim"] == STUB_DIM

        health = client.get("/api/health").json()
        assert health["embedding"]["provider"] == "openai_compatible"
        assert health["embedding"]["is_semantic"] is True
        assert health["embedding"]["dim"] == STUB_DIM
        assert health["vector_store"]["points"] == 1
        assert health["vector_store"]["dim"] == STUB_DIM

        answer = client.post("/api/query", json={"question": "年假有几天？"}).json()
        assert answer["mode"] == "offline_extractive"
        assert answer["citations"], "should retrieve through Qdrant dense vectors"
        assert answer["citations"][0]["filename"] == "annual.md"
        assert answer["citations"][0]["vector_score"] > 0.05
        assert answer["retrieval"]["embedding_provider"] == "openai_compatible"

        # real HTTP requests were made with the OpenAI-compatible payload
        assert StubEmbeddingHandler.requests
        first = StubEmbeddingHandler.requests[0]
        assert first["path"] == "/v1/embeddings"
        assert first["auth"] == "Bearer sk-stub"
        assert first["body"]["model"] == "stub-embedding"
        assert first["body"]["encoding_format"] == "float"
        assert isinstance(first["body"]["input"], list)

        updated = settings.__class__(**{**settings.__dict__, "embedding_model": "stub-embedding-v2"})
        client2 = TestClient(create_app(updated))
        health2 = client2.get("/api/health").json()
        assert health2["index"]["startup"]["rebuilt"] is True
        assert "embedding signature changed" in health2["index"]["startup"]["reason"]
        assert health2["embedding"]["provider"] == "openai_compatible"
        assert health2["vector_store"]["points"] == 1
        assert health2["vector_store"]["collection"] != health["vector_store"]["collection"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
