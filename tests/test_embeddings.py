import math
from pathlib import Path

from app import embeddings
from app.config import Settings
from app.embeddings import (
    EmbeddingError,
    LocalHashEmbedding,
    OpenAICompatibleEmbedding,
    build_embedding_provider,
)


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def test_local_hash_is_deterministic_and_normalized():
    provider = LocalHashEmbedding(dim=128)
    vector = provider.embed_query("年假有几天 VPN")
    assert len(vector) == 128
    assert vector == provider.embed_documents(["年假有几天 VPN"])[0]
    assert math.isclose(math.sqrt(sum(value * value for value in vector)), 1.0, rel_tol=1e-4)
    assert provider.embed_query("   ") == [0.0] * 128
    assert provider.signature == "local_hash:hashed-char-ngram-128"


def test_openai_embedding_request_and_index_ordering(monkeypatch):
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured.update(url=url, headers=headers, json=json, timeout=timeout)
        return FakeResponse(
            200,
            {
                "data": [
                    {"index": 1, "embedding": [0.0, 1.0]},
                    {"index": 0, "embedding": [1.0, 0.0]},
                ]
            },
        )

    monkeypatch.setattr(embeddings.httpx, "post", fake_post)
    provider = OpenAICompatibleEmbedding(
        base_url="https://embed.example.test/v1/", api_key="sk-test", model="embed-model", timeout=5, batch_size=2
    )
    vectors = provider.embed_documents(["first", "second"])
    assert vectors == [[1.0, 0.0], [0.0, 1.0]]
    assert provider.dim == 2
    assert provider.signature == "openai_compatible:embed-model"
    assert captured["url"] == "https://embed.example.test/v1/embeddings"
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    assert captured["json"] == {"model": "embed-model", "input": ["first", "second"], "encoding_format": "float"}
    assert captured["timeout"] == 5


def test_openai_embedding_sends_optional_dimensions(monkeypatch):
    captured = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["json"] = json
        return FakeResponse(200, {"data": [{"index": 0, "embedding": [0.1, 0.2]}]})

    monkeypatch.setattr(embeddings.httpx, "post", fake_post)
    provider = OpenAICompatibleEmbedding(
        base_url="https://x.test/v1", api_key="k", model="m", dimensions=1024
    )
    provider.embed_documents(["hello"])
    assert captured["json"]["dimensions"] == 1024
    assert captured["json"]["model"] == "m"


def test_openai_embedding_batches_requests(monkeypatch):
    calls = []

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append(json["input"])
        return FakeResponse(
            200,
            {"data": [{"index": i, "embedding": [float(len(text))]} for i, text in enumerate(json["input"])]},
        )

    monkeypatch.setattr(embeddings.httpx, "post", fake_post)
    provider = OpenAICompatibleEmbedding(base_url="https://x.test/v1", api_key="k", model="m", batch_size=2)
    vectors = provider.embed_documents(["a", "bb", "ccc"])
    assert [len(call) for call in calls] == [2, 1]
    assert vectors == [[1.0], [2.0], [3.0]]


def test_openai_embedding_errors_are_wrapped(monkeypatch):
    def post_401(url, headers=None, json=None, timeout=None):
        return FakeResponse(401, text="invalid api key")

    monkeypatch.setattr(embeddings.httpx, "post", post_401)
    provider = OpenAICompatibleEmbedding(base_url="https://x.test/v1", api_key="k", model="m")
    try:
        provider.embed_documents(["hello"])
        raise AssertionError("should raise")
    except EmbeddingError as exc:
        assert "401" in str(exc)

    def post_wrong_count(url, headers=None, json=None, timeout=None):
        return FakeResponse(200, {"data": [{"index": 0, "embedding": [1.0]}]})

    monkeypatch.setattr(embeddings.httpx, "post", post_wrong_count)
    try:
        provider.embed_documents(["a", "b"])
        raise AssertionError("should raise")
    except EmbeddingError as exc:
        assert "条数不匹配" in str(exc)

    def post_network_error(url, headers=None, json=None, timeout=None):
        raise embeddings.httpx.ConnectError("connection refused")

    monkeypatch.setattr(embeddings.httpx, "post", post_network_error)
    try:
        provider.embed_documents(["a"])
        raise AssertionError("should raise")
    except EmbeddingError as exc:
        assert "请求失败" in str(exc)


def test_build_provider_selection():
    local = build_embedding_provider(
        Settings(db_path=Path("x.db"), embedding_provider="auto", embedding_api_key="")
    )
    assert local.name == "local_hash"

    remote = build_embedding_provider(
        Settings(
            db_path=Path("x.db"),
            embedding_provider="auto",
            embedding_api_key="sk-test",
            embedding_model="text-embedding-3-small",
        )
    )
    assert remote.name == "openai_compatible" and remote.model == "text-embedding-3-small"

    explicit_local = build_embedding_provider(
        Settings(db_path=Path("x.db"), embedding_provider="local_hash", embedding_api_key="sk-test", hash_dim=64)
    )
    assert explicit_local.name == "local_hash" and explicit_local.dim == 64

    try:
        build_embedding_provider(Settings(db_path=Path("x.db"), embedding_provider="nope"))
        raise AssertionError("should raise")
    except EmbeddingError as exc:
        assert "未知的 APP_EMBEDDING_PROVIDER" in str(exc)
