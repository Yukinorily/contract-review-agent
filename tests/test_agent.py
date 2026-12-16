import json
import sqlite3

from fastapi.testclient import TestClient

from app import store
from app.agent_service import run_agent
from app.config import Settings
from app.main import create_app

CALL_COUNTER = {"n": 0}


def make_settings(tmp_path, **overrides):
    values = {
        "db_path": tmp_path / "test.db",
        "qdrant_path": tmp_path / "qdrant",
        "qdrant_collection": "test_chunks",
        "embedding_provider": "local_hash",
        "hash_dim": 128,
        "llm_api_key": "",
        "llm_base_url": "https://example.invalid/v1",
        "llm_model": "stub-model",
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
    content = (
        "# 年假制度\n\n员工每年享有 10 天带薪年假。\n\n"
        "## 申请流程\n\n提前 3 个工作日在 HR 系统提交申请，由直属主管审批。\n"
    ).encode("utf-8")
    result = client.post(
        "/api/documents", files=[("files", ("policy.md", content, "text/markdown"))]
    ).json()["results"][0]
    assert result["ok"] is True


def tool_call(name, args, call_id=None):
    CALL_COUNTER["n"] += 1
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": call_id or f"call_{CALL_COUNTER['n']}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }
        ],
    }


def assistant_text(text):
    return {"role": "assistant", "content": text}


def fake_chat(sequence):
    remaining = list(sequence)

    def _chat(messages):
        if not remaining:
            raise AssertionError("unexpected extra LLM call")
        return remaining.pop(0)

    return _chat, remaining


def agent_deps(client):
    return client.app.state.settings, client.app.state.provider, client.app.state.vector_store


def test_agent_search_knowledge_then_answer(tmp_path):
    client = make_client(tmp_path)
    upload_policy(client)
    settings, provider, vector_store = agent_deps(client)

    chat, _ = fake_chat(
        [
            tool_call("search_knowledge", {"query": "年假有几天"}),
            assistant_text("员工每年享有 10 天带薪年假 [1]。"),
        ]
    )
    seen = []

    def spy(messages):
        seen.append(list(messages))
        return chat(messages)

    result = run_agent(settings, provider, vector_store, "年假有几天？", actor="tester", chat_fn=spy)
    assert result["status"] == "answered" and result["mode"] == "agent_llm" and result["agent"] is True
    assert result["answer"] == "员工每年享有 10 天带薪年假 [1]。"
    assert result["steps"] == 2 and result["tool_calls_used"] == 1
    assert result["citations"], "search_knowledge should produce citations"
    assert result["citations"][0]["filename"] == "policy.md"
    assert [c["n"] for c in result["citations"]] == list(range(1, len(result["citations"]) + 1))
    assert result["tool_trace"][0]["tool"] == "search_knowledge"
    assert result["tool_trace"][0]["status"] == "ok"
    assert len(seen) == 2
    assert seen[0][-1]["role"] == "user"
    assert seen[1][-1]["role"] == "tool" and seen[1][-1]["tool_call_id"]
    assert "[1] 来源：policy.md" in seen[1][-1]["content"]
    actions = store.list_audit(settings.db_path, 100)
    assert any(a["action"] == "agent_chat" and a["outcome"] == "answered" for a in actions)


def test_agent_get_ticket_tool(tmp_path):
    client = make_client(tmp_path)
    settings, provider, vector_store = agent_deps(client)
    assert len(store.list_tickets(settings.db_path)) == 3

    chat, _ = fake_chat(
        [
            tool_call("get_ticket", {"ticket_id": "inc-1002"}),
            assistant_text("工单 INC-1002 优先级 P1，状态为处理中。"),
        ]
    )
    result = run_agent(settings, provider, vector_store, "帮我查一下工单 INC-1002", chat_fn=chat)
    assert result["status"] == "answered"
    assert result["tool_trace"][0]["tool"] == "get_ticket"
    assert result["tool_trace"][0]["status"] == "ok"
    assert result["tool_trace"][0]["ticket"]["id"] == "INC-1002"
    assert result["tool_trace"][0]["ticket"]["status"] == "in_progress"
    assert result["citations"] == []


def test_agent_unknown_ticket_tool_returns_not_found(tmp_path):
    client = make_client(tmp_path)
    settings, provider, vector_store = agent_deps(client)
    chat, _ = fake_chat(
        [
            tool_call("get_ticket", {"ticket_id": "INC-9999"}),
            assistant_text("没有找到工单 INC-9999。"),
        ]
    )
    result = run_agent(settings, provider, vector_store, "查工单 INC-9999", chat_fn=chat)
    assert result["tool_trace"][0]["status"] == "not_found"
    assert result["status"] == "answered"


def test_create_ticket_requires_confirmation_idempotent_reject_expire(tmp_path):
    client = make_client(tmp_path)
    settings, provider, vector_store = agent_deps(client)
    db = settings.db_path
    before = store.list_tickets(db)
    assert len(before) == 3
    assert store.get_ticket(db, "INC-1004") is None

    create_payload = {"title": "VPN 无法连接", "description": "远程办公 VPN 提示 MFA 超时", "priority": "P1"}
    pending_result = run_agent(
        settings,
        provider,
        vector_store,
        "帮我创建一个 VPN 无法连接的工单",
        actor="alice",
        chat_fn=lambda messages: tool_call("create_ticket", create_payload),
    )
    assert pending_result["status"] == "pending_confirmation"
    assert pending_result["tool_trace"][0]["status"] == "pending_confirmation"
    pending = pending_result["pending_confirmation"]
    assert pending["tool"] == "create_ticket" and pending["args"]["priority"] == "P1"
    # write tool must NOT write before confirmation
    assert len(store.list_tickets(db)) == 3
    assert store.get_ticket(db, "INC-1004") is None

    approved = store.confirm_action(db, pending["id"], True, "approver")
    assert approved["status"] == "approved"
    ticket = approved["ticket"]
    assert ticket["id"] == "INC-1004" and ticket["requester"] == "alice" and ticket["priority"] == "P1"
    assert store.get_ticket(db, "INC-1004")["title"] == "VPN 无法连接"
    assert len(store.list_tickets(db)) == 4

    repeated = store.confirm_action(db, pending["id"], True, "approver")
    assert repeated["status"] == "already_approved" and repeated["ticket"]["id"] == "INC-1004"
    assert len(store.list_tickets(db)) == 4, "confirmation must be idempotent"

    rejected_pending = run_agent(
        settings,
        provider,
        vector_store,
        "再建一个工单",
        chat_fn=lambda messages: tool_call(
            "create_ticket", {"title": "待拒绝工单", "description": "不应落库", "priority": "P3"}
        ),
    )["pending_confirmation"]
    rejected = store.confirm_action(db, rejected_pending["id"], False, "approver")
    assert rejected["status"] == "rejected"
    assert len(store.list_tickets(db)) == 4

    expired_pending = run_agent(
        settings,
        provider,
        vector_store,
        "再建一个会过期的工单",
        chat_fn=lambda messages: tool_call(
            "create_ticket", {"title": "过期工单", "description": "不应落库", "priority": "P3"}
        ),
    )["pending_confirmation"]
    with sqlite3.connect(str(db)) as connection:
        connection.execute(
            "UPDATE pending_actions SET expires_at = '2000-01-01T00:00:00+00:00' WHERE id = ?",
            (expired_pending["id"],),
        )
    expired = store.confirm_action(db, expired_pending["id"], True, "approver")
    assert expired["status"] == "expired"
    assert len(store.list_tickets(db)) == 4

    actions = [(a["action"], a["outcome"]) for a in store.list_audit(db, 200)]
    assert any(a == "propose_create_ticket" for a, _ in actions)
    assert any(a == "create_ticket" and outcome.startswith("approved:INC-1004") for a, outcome in actions)
    assert any(a == "confirm_action" and outcome == "rejected" for a, outcome in actions)
    assert any(a == "confirm_action" and outcome == "expired" for a, outcome in actions)
    assert all(a["actor"] for a in store.list_audit(db, 200))


def test_agent_invalid_create_ticket_args_do_not_create_pending(tmp_path):
    client = make_client(tmp_path)
    settings, provider, vector_store = agent_deps(client)
    chat, _ = fake_chat(
        [
            tool_call("create_ticket", {"title": "", "description": "缺少标题", "priority": "P9"}),
            assistant_text("工单标题不能为空，并且优先级只能是 P1/P2/P3，请补充。"),
        ]
    )
    result = run_agent(settings, provider, vector_store, "帮我建个工单", chat_fn=chat)
    assert result["status"] == "answered"
    assert result["pending_confirmation"] is None
    assert result["tool_trace"][0]["status"] == "invalid_args"
    assert len(store.list_tickets(settings.db_path)) == 3


def test_agent_max_steps_and_max_tool_calls(tmp_path):
    client = make_client(tmp_path, agent_max_steps=2)
    upload_policy(client)
    settings, provider, vector_store = agent_deps(client)
    calls = {"count": 0}

    def always_search(messages):
        calls["count"] += 1
        return tool_call("search_knowledge", {"query": "年假"})

    result = run_agent(settings, provider, vector_store, "一直检索", chat_fn=always_search)
    assert result["status"] == "stopped_limit"
    assert "最大推理步数上限" in result["answer"]
    assert result["steps"] == 2 and len(result["tool_trace"]) == 2
    assert calls["count"] == 2

    client2 = make_client(tmp_path / "tool_limit", agent_max_tool_calls=1)
    settings2, provider2, vector_store2 = agent_deps(client2)

    def two_calls(messages):
        return {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "a", "type": "function", "function": {"name": "get_ticket", "arguments": '{"ticket_id": "INC-1001"}'}},
                {"id": "b", "type": "function", "function": {"name": "get_ticket", "arguments": '{"ticket_id": "INC-1002"}'}},
            ],
        }

    result2 = run_agent(settings2, provider2, vector_store2, "查两个工单", chat_fn=two_calls)
    assert result2["status"] == "stopped_limit"
    assert "最大工具调用次数上限" in result2["answer"]
    assert len(result2["tool_trace"]) == 1


def test_agent_api_chat_and_confirm(tmp_path, monkeypatch):
    import app.agent_service as agent_service

    client = make_client(tmp_path, llm_api_key="test-key")
    sequence = [
        tool_call("create_ticket", {"title": "VPN 故障", "description": "VPN 无法连接", "priority": "P2"})
    ]
    monkeypatch.setattr(agent_service, "call_llm_with_tools", lambda settings, messages: sequence.pop(0))

    chat = client.post("/api/agent/chat", json={"message": "帮我创建一个 VPN 故障工单", "actor": "alice"})
    assert chat.status_code == 200
    data = chat.json()
    assert data["status"] == "pending_confirmation" and data["mode"] == "agent_llm"
    assert data["agent"] is True and data["model"] == "stub-model"
    confirmation_id = data["pending_confirmation"]["id"]
    assert len(client.get("/api/tickets").json()["tickets"]) == 3

    rejected = client.post(
        "/api/agent/confirm", json={"confirmation_id": confirmation_id, "approve": False, "actor": "bob"}
    ).json()
    assert rejected["status"] == "rejected"
    assert len(client.get("/api/tickets").json()["tickets"]) == 3

    sequence.append(
        tool_call("create_ticket", {"title": "VPN 故障", "description": "VPN 无法连接", "priority": "P2"})
    )
    chat2 = client.post("/api/agent/chat", json={"message": "再建一个 VPN 故障工单", "actor": "alice"}).json()
    cid2 = chat2["pending_confirmation"]["id"]
    approved = client.post(
        "/api/agent/confirm", json={"confirmation_id": cid2, "approve": True, "actor": "bob"}
    ).json()
    assert approved["status"] == "approved"
    assert approved["ticket"]["id"] == "INC-1004" and approved["ticket"]["requester"] == "alice"
    tickets = client.get("/api/tickets").json()["tickets"]
    assert len(tickets) == 4 and any(t["id"] == "INC-1004" for t in tickets)

    again = client.post("/api/agent/confirm", json={"confirmation_id": cid2, "approve": True}).json()
    assert again["status"] == "already_approved"
    assert len(client.get("/api/tickets").json()["tickets"]) == 4

    missing = client.post("/api/agent/confirm", json={"confirmation_id": "conf_missing", "approve": True})
    assert missing.status_code == 404

    audit_actions = [entry["action"] for entry in client.get("/api/audit").json()["audit"]]
    assert "agent_chat" in audit_actions and "create_ticket" in audit_actions


def test_agent_fallback_without_llm_and_on_llm_failure(tmp_path, monkeypatch):
    import app.agent_service as agent_service

    client = make_client(tmp_path, llm_api_key="")
    upload_policy(client)
    result = client.post("/api/agent/chat", json={"message": "年假有几天？"}).json()
    assert result["mode"] == "agent_fallback_rag" and result["status"] == "answered"
    assert result["tool_trace"] == [] and result["pending_confirmation"] is None
    assert result["citations"], "fallback should still answer from RAG"
    assert "未配置 LLM" in result["warning"]

    client2 = make_client(tmp_path / "llm_fail", llm_api_key="test-key")
    upload_policy(client2)

    def boom(settings, messages):
        raise RuntimeError("simulated upstream timeout")

    monkeypatch.setattr(agent_service, "call_llm_with_tools", boom)
    result2 = client2.post("/api/agent/chat", json={"message": "年假有几天？"}).json()
    assert result2["mode"] == "agent_fallback_rag"
    assert "Agent 执行失败" in result2["warning"] and "simulated upstream timeout" in result2["warning"]
    assert result2["citations"]
