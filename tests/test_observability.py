import json

from fastapi.testclient import TestClient

from app import observability
from app.config import Settings
from app.main import create_app
from app.prompts import PROMPT_VERSION


class FakeChatResponse:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload
        self.text = ""

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def make_settings(tmp_path, **overrides):
    values = {
        "db_path": tmp_path / "test.db",
        "qdrant_path": tmp_path / "qdrant",
        "qdrant_collection": "test_chunks",
        "embedding_provider": "local_hash",
        "hash_dim": 128,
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


def upload_policy(client):
    content = "# 年假制度\n\n员工每年享有 10 天带薪年假。\n\n## 申请流程\n\n提前 3 个工作日在 HR 系统申请。".encode("utf-8")
    result = client.post(
        "/api/documents", files=[("files", ("policy.md", content, "text/markdown"))]
    ).json()["results"][0]
    assert result["ok"] is True


def test_query_logs_agent_fallback_stats_feedback_and_prompt_version(tmp_path):
    client = make_client(tmp_path)
    upload_policy(client)

    rag = client.post("/api/query", json={"question": "年假有几天？", "actor": "alice"}).json()
    assert rag["mode"] == "offline_extractive"
    assert rag["log_id"].startswith("q_")
    assert rag["prompt_version"] == PROMPT_VERSION
    assert rag["input_tokens"] == 0 and rag["output_tokens"] == 0
    assert rag["retrieval_ms"] is not None and rag["generation_ms"] is not None

    no_answer = client.post("/api/query", json={"question": "？？？", "actor": "alice"}).json()
    assert no_answer["mode"] == "no_answer" and no_answer["log_id"].startswith("q_")

    agent = client.post("/api/agent/chat", json={"message": "年假有几天？", "actor": "bob"}).json()
    assert agent["mode"] == "agent_fallback_rag" and agent["log_id"].startswith("q_")
    assert agent["prompt_version"] == PROMPT_VERSION

    logs = client.get("/api/logs?limit=10").json()["logs"]
    assert len(logs) == 3, "RAG fallback inside agent must not create a duplicate rag log"
    kinds = sorted(entry["kind"] for entry in logs)
    assert kinds == ["agent", "rag", "rag"]
    agent_log = next(entry for entry in logs if entry["kind"] == "agent")
    assert agent_log["mode"] == "agent_fallback_rag"
    assert agent_log["meta"].get("fallback_reason") == "llm_not_configured"
    assert agent_log["actor"] == "bob"
    assert agent_log["prompt_version"] == PROMPT_VERSION

    stats = client.get("/api/stats").json()
    assert stats["total_requests"] == 3
    assert stats["by_kind"] == {"rag": 2, "agent": 1}
    assert stats["by_mode"]["offline_extractive"] == 1
    assert stats["by_mode"]["no_answer"] == 1
    assert stats["by_mode"]["agent_fallback_rag"] == 1
    assert stats["tokens"] == {"input": 0, "output": 0}
    assert stats["estimated_cost"] == 0
    assert stats["pricing_configured"] is False
    assert stats["currency"] == "CNY"
    assert stats["prompt_version"] == PROMPT_VERSION
    assert stats["feedback"] == {"up": 0, "down": 0, "positive_rate": None}
    assert stats["latency_ms"]["avg"] >= 0

    first_id = rag["log_id"]
    second_id = no_answer["log_id"]
    fb_up = client.post(
        f"/api/logs/{first_id}/feedback", json={"helpful": True, "actor": "alice"}
    )
    assert fb_up.status_code == 200 and fb_up.json()["feedback"] == "up"
    fb_down = client.post(
        f"/api/logs/{second_id}/feedback", json={"helpful": False, "comment": "没检索到", "actor": "alice"}
    )
    assert fb_down.status_code == 200 and fb_down.json()["feedback"] == "down"
    assert client.post("/api/logs/q_missing/feedback", json={"helpful": True}).status_code == 404

    updated = {entry["id"]: entry for entry in client.get("/api/logs?limit=10").json()["logs"]}
    assert updated[first_id]["feedback"] == "up"
    assert updated[second_id]["feedback"] == "down"
    assert updated[second_id]["feedback_comment"] == "没检索到"
    stats = client.get("/api/stats").json()
    assert stats["feedback"] == {"up": 1, "down": 1, "positive_rate": 0.5}
    audit_actions = [entry["action"] for entry in client.get("/api/audit?limit=20").json()["audit"]]
    assert "query_feedback" in audit_actions


def test_llm_token_usage_and_cost_are_logged(tmp_path, monkeypatch):
    import app.generation as generation

    def fake_post(url, headers=None, json=None, timeout=None):
        return FakeChatResponse(
            {
                "choices": [{"message": {"content": "员工每年享有 10 天带薪年假 [1]。"}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
            }
        )

    monkeypatch.setattr(generation.httpx, "post", fake_post)
    client = make_client(
        tmp_path,
        llm_api_key="test-key",
        llm_model="qwen-plus",
        llm_price_input_per_1m=2.0,
        llm_price_output_per_1m=8.0,
        cost_currency="CNY",
    )
    upload_policy(client)

    answer = client.post("/api/query", json={"question": "年假有几天？", "actor": "alice"}).json()
    assert answer["mode"] == "llm" and answer["model"] == "qwen-plus"
    assert answer["input_tokens"] == 1000 and answer["output_tokens"] == 500
    assert answer["cost"] == 0.006  # 1000/1e6*2 + 500/1e6*8
    assert answer["currency"] == "CNY"
    assert answer["log_id"].startswith("q_")

    log = client.get("/api/logs?limit=1").json()["logs"][0]
    assert log["kind"] == "rag" and log["status"] == "ok"
    assert log["input_tokens"] == 1000 and log["output_tokens"] == 500
    assert log["cost"] == 0.006
    assert log["model"] == "qwen-plus"
    assert log["prompt_version"] == PROMPT_VERSION

    stats = client.get("/api/stats").json()
    assert stats["tokens"] == {"input": 1000, "output": 500}
    assert stats["estimated_cost"] == 0.006
    assert stats["pricing_configured"] is True


def test_agent_aggregates_llm_usage_across_steps(tmp_path, monkeypatch):
    import app.agent_service as agent_service

    responses = [
        {
            "role": "assistant",
            "content": "",
            "usage": {"input_tokens": 100, "output_tokens": 20},
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "search_knowledge", "arguments": json.dumps({"query": "年假"})},
                }
            ],
        },
        {
            "role": "assistant",
            "content": "员工每年享有 10 天带薪年假 [1]。",
            "usage": {"input_tokens": 150, "output_tokens": 30},
        },
    ]

    def fake_chat(settings, messages):
        return responses.pop(0)

    monkeypatch.setattr(agent_service, "call_llm_with_tools", fake_chat)
    client = make_client(
        tmp_path,
        llm_api_key="test-key",
        llm_model="qwen-plus",
        llm_price_input_per_1m=2.0,
        llm_price_output_per_1m=8.0,
    )
    upload_policy(client)

    result = client.post("/api/agent/chat", json={"message": "年假有几天？", "actor": "carol"}).json()
    assert result["status"] == "answered" and result["steps"] == 2
    assert result["input_tokens"] == 250 and result["output_tokens"] == 50
    assert result["llm_calls"] == 2
    assert result["cost"] == round(250 / 1_000_000 * 2 + 50 / 1_000_000 * 8, 6)
    log = client.get("/api/logs?limit=1").json()["logs"][0]
    assert log["kind"] == "agent"
    assert log["input_tokens"] == 250 and log["output_tokens"] == 50
    assert log["meta"]["llm_calls"] == 2
    assert log["steps"] == 2 and log["citations_count"] == len(result["citations"]) >= 1


def test_prompt_version_override_and_registry(tmp_path):
    default_settings = make_settings(tmp_path)
    assert observability.active_prompt_version(default_settings) == PROMPT_VERSION
    override = make_settings(tmp_path / "v2", prompt_version_override="canary-2026-12-16")
    assert observability.active_prompt_version(override) == "canary-2026-12-16"
    assert observability.estimate_cost(default_settings, 1000, 1000) == 0.0
    priced = make_settings(tmp_path / "v2", llm_price_input_per_1m=3.0, llm_price_output_per_1m=6.0)
    assert observability.estimate_cost(priced, 1000, 500) == 0.006
