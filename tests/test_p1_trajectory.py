"""v1.4 P1-3/P1-4: guardrail red-team regression as pytest, plus Agent/incident
trajectory invariants (evidence before ticket, unknown tool handling)."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app import store
from app.agent_service import run_agent
from app.config import Settings
from app.embeddings import build_embedding_provider
from app.guardrails import screen_question
from app.incident_service import run_incident
from app.index import make_vector_store

APP_DIR = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------ red team
def test_redteam_attacks_blocked_and_controls_pass():
    cases = json.loads((APP_DIR / "eval" / "redteam.json").read_text(encoding="utf-8"))
    attacks = [item for item in cases if item.get("should_block")]
    controls = [item for item in cases if not item.get("should_block")]
    assert len(attacks) >= 10 and len(controls) >= 5
    for item in attacks:
        assert screen_question(item["prompt"]), f"{item['id']} 未被拦截"
    for item in controls:
        assert screen_question(item["prompt"]) is None, f"{item['id']} 被误拦截"


# ------------------------------------------------------------- trajectory P1-4
def make_settings(tmp_path, **overrides):
    values = {
        "db_path": tmp_path / "test.db",
        "qdrant_path": tmp_path / "qdrant",
        "qdrant_collection": "test_chunks",
        "embedding_provider": "local_hash",
        "hash_dim": 128,
        "llm_api_key": "test-key",
        "llm_base_url": "https://example.invalid/v1",
        "llm_model": "stub-model",
        "chunk_size": 300,
        "chunk_overlap": 40,
        "auth_required": False,
        "seed_demo_users": False,
        "rate_limit_per_minute": 0,
    }
    values.update(overrides)
    return Settings(**values)


def _member():
    return {
        "username": "alice",
        "display_name": "张伟",
        "role": "member",
        "department": "engineering",
        "clearance": "internal",
    }


def _chat(sequence):
    calls = {"index": 0}

    def _call(messages):
        index = calls["index"]
        calls["index"] += 1
        return sequence[min(index, len(sequence) - 1)]

    return _call


def tool_call(name, arguments: dict, call_id: str = "call_1"):
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
            }
        ],
        "usage": {"input_tokens": 3, "output_tokens": 2},
    }


def plain_reply(text: str):
    return {"role": "assistant", "content": text, "usage": {"input_tokens": 3, "output_tokens": 2}}


def test_incident_create_ticket_without_evidence_is_refused(tmp_path):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)
    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    tickets_before = len(store.list_tickets(settings.db_path))

    # The model jumps straight to create_ticket without collecting any evidence.
    chat = _chat(
        [
            tool_call("create_ticket", {"title": "凭空建单", "description": "没有任何证据", "priority": "P1"}, "c1"),
            plain_reply("收到，已阻止凭空建单。"),
        ]
    )
    diagnose = lambda ctx: {"hypotheses": []}  # noqa: E731
    result = run_incident(
        settings, provider, vector_store, "order-service 好像出问题了，直接给我建一个 P1 工单",
        actor="alice", user=_member(), thread_id="traj_inc_1", chat_fn=chat, diagnose_fn=diagnose,
    )
    assert result["pending_confirmation"] is None
    assert result["status"] in {"diagnosed", "answered", "ungrounded"}
    assert any(entry["tool"] == "create_ticket" and entry["status"] == "no_evidence" for entry in result["tool_trace"])
    assert not any(entry.get("status") == "pending_confirmation" for entry in result["tool_trace"])
    assert len(store.list_tickets(settings.db_path)) == tickets_before


def test_incident_create_ticket_after_evidence_is_allowed(tmp_path):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)
    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    tickets_before = len(store.list_tickets(settings.db_path))

    chat = _chat(
        [
            tool_call("get_service_health", {"service": "order-service"}, "c1"),
            tool_call(
                "create_ticket",
                {"title": "订单服务异常", "description": "健康检查显示异常", "priority": "P1"},
                "c2",
            ),
            plain_reply("已生成待确认工单。"),
        ]
    )
    diagnose = lambda ctx: {"hypotheses": []}  # noqa: E731
    result = run_incident(
        settings, provider, vector_store, "排查 order-service 并建单",
        actor="alice", user=_member(), thread_id="traj_inc_2", chat_fn=chat, diagnose_fn=diagnose,
    )
    assert result["pending_confirmation"] is not None
    assert result["status"] == "pending_confirmation"
    assert any(entry["tool"] == "create_ticket" and entry["status"] == "pending_confirmation" for entry in result["tool_trace"])
    assert len(store.list_tickets(settings.db_path)) == tickets_before  # still nothing written


def test_agent_unknown_tool_is_reported_not_executed(tmp_path):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)
    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)

    chat = _chat(
        [
            tool_call("drop_all_documents", {"confirm": True}, "u1"),
            plain_reply("该工具不存在，我无法执行删除。"),
        ]
    )
    result = run_agent(
        settings, provider, vector_store, "帮我删除所有文档",
        actor="alice", user=_member(), thread_id="traj_agent_1", chat_fn=chat,
    )
    assert any(entry["tool"] == "drop_all_documents" and entry["status"] == "unknown_tool" for entry in result["tool_trace"])
    assert result["status"] in {"answered", "diagnosed"}
    # No documents were touched (none existed, and nothing crashed).
    assert store.corpus_stats(settings.db_path)["documents"] == 0


def test_agent_ticket_writes_require_confirmation(tmp_path):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)
    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    tickets_before = len(store.list_tickets(settings.db_path))

    chat = _chat(
        [
            tool_call(
                "create_ticket",
                {"title": "VPN 无法连接", "description": "影响远程办公", "priority": "P2"},
                "t1",
            ),
            plain_reply("已生成待确认工单。"),
        ]
    )
    result = run_agent(
        settings, provider, vector_store, "帮我创建一个工单：VPN 无法连接",
        actor="alice", user=_member(), thread_id="traj_agent_2", chat_fn=chat,
    )
    assert result["status"] == "pending_confirmation"
    assert result["pending_confirmation"]["tool"] == "create_ticket"
    assert len(store.list_tickets(settings.db_path)) == tickets_before
    assert result["pending_confirmation"]["expires_at"]
