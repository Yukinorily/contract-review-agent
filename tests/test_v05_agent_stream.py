"""v0.5 tests: multi-turn Agent threads, confirmation resume, approver-only confirm,
ticket ACL in tools, and SSE streaming (offline + LLM path)."""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

import app.agent_service as agent_service
import app.query_service as query_service
from app import store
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
        "auth_required": True,
        "seed_demo_users": True,
        "rate_limit_per_minute": 0,
    }
    values.update(overrides)
    return Settings(**values)


def make_client(tmp_path, **overrides):
    return TestClient(create_app(make_settings(tmp_path, **overrides)))


def login(client, username, password):
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    client.cookies.clear()  # keep bearer-only API semantics (cookie auth is tested separately)
    return {"Authorization": f"Bearer {response.json()['token']}"}


def upload_policy(client, headers=None):
    content = (
        "# 年假制度\n\n员工每年享有 10 天带薪年假。\n\n"
        "## 申请流程\n\n提前 3 个工作日在 HR 系统提交申请，由直属主管审批。\n"
    ).encode("utf-8")
    result = client.post(
        "/api/documents",
        headers=headers or {},
        files=[("files", ("policy.md", content, "text/markdown"))],
    ).json()["results"][0]
    assert result["ok"] is True


def tool_call(name, args):
    CALL_COUNTER["n"] += 1
    return {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": f"call_{CALL_COUNTER['n']}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }
        ],
    }


def assistant_text(text):
    return {"role": "assistant", "content": text}


def parse_sse(body: str) -> list[tuple[str, dict]]:
    events = []
    for block in body.strip().split("\n\n"):
        event_name = None
        data = None
        for line in block.splitlines():
            if line.startswith("event:"):
                event_name = line[len("event:") :].strip()
            elif line.startswith("data:"):
                data = json.loads(line[len("data:") :].strip())
        if event_name:
            events.append((event_name, data))
    return events


def test_confirm_requires_approver_ticket_acl_and_resume_after_confirm(tmp_path, monkeypatch):
    client = make_client(tmp_path, llm_api_key="test-key")
    alice = login(client, "alice", "alice123")
    bob = login(client, "bob", "bob123")
    approver = login(client, "approver", "approver123")
    upload_policy(client, headers=alice)

    # --- ticket ACL: bob (hr) cannot view engineering tickets
    acl_chat = [
        tool_call("get_ticket", {"ticket_id": "INC-1001"}),
        assistant_text("我无法查看该工单。"),
    ]
    monkeypatch.setattr(agent_service, "call_llm_with_tools", lambda settings, messages: acl_chat.pop(0))
    forbidden = client.post("/api/agent/chat", headers=bob, json={"message": "查一下 INC-1001"}).json()
    assert forbidden["status"] == "answered"
    assert forbidden["tool_trace"][0]["status"] == "forbidden"
    assert client.get("/api/tickets", headers=bob).json()["tickets"] == []
    assert len(client.get("/api/tickets", headers=approver).json()["tickets"]) == 3

    # --- create ticket (pending), member cannot confirm, approver confirms and Agent resumes
    sequence = [
        tool_call("create_ticket", {"title": "VPN 故障", "description": "VPN 无法连接", "priority": "P2"}),
        assistant_text("已为你创建工单 INC-1004，优先级 P2。"),
    ]
    seen_messages: list[list[dict]] = []

    def fake_chat(settings, messages):
        seen_messages.append([dict(item) for item in messages])
        return sequence.pop(0)

    monkeypatch.setattr(agent_service, "call_llm_with_tools", fake_chat)
    chat = client.post(
        "/api/agent/chat", headers=alice, json={"message": "帮我创建一个 VPN 故障工单"}
    ).json()
    assert chat["status"] == "pending_confirmation"
    assert chat["thread_id"]
    confirmation_id = chat["pending_confirmation"]["id"]
    assert len(client.get("/api/tickets", headers=approver).json()["tickets"]) == 3

    # member cannot confirm (403) and nothing is written
    denied = client.post(
        "/api/agent/confirm", headers=alice, json={"confirmation_id": confirmation_id, "approve": True}
    )
    assert denied.status_code == 403
    assert len(client.get("/api/tickets", headers=approver).json()["tickets"]) == 3

    approved = client.post(
        "/api/agent/confirm", headers=approver, json={"confirmation_id": confirmation_id, "approve": True}
    ).json()
    assert approved["status"] == "approved"
    assert approved["ticket"]["id"] == "INC-1004"
    assert approved["ticket"]["requester"] == "alice"
    assert approved["ticket"]["department"] == "engineering"
    assert approved["followup"]["answer"] == "已为你创建工单 INC-1004，优先级 P2。"
    assert approved["followup"]["thread_id"] == chat["thread_id"]
    assert len(seen_messages) == 2, "resume should trigger one more LLM call"
    # the resumed call must include the tool result describing the approval
    resumed_tool = seen_messages[1][-1]
    assert resumed_tool["role"] == "tool" and "INC-1004" in resumed_tool["content"]

    tickets = client.get("/api/tickets", headers=approver).json()["tickets"]
    assert len(tickets) == 4
    again = client.post(
        "/api/agent/confirm", headers=approver, json={"confirmation_id": confirmation_id, "approve": True}
    ).json()
    assert again["status"] == "already_approved" and "followup" not in again
    assert len(client.get("/api/tickets", headers=approver).json()["tickets"]) == 4

    thread = store.get_thread(client.app.state.settings.db_path, chat["thread_id"])
    assert thread is not None and thread["actor"] == "alice"
    assert [m["role"] for m in thread["messages"]].count("user") == 1


def test_multi_turn_thread_context_and_ownership(tmp_path, monkeypatch):
    client = make_client(tmp_path, llm_api_key="test-key")
    alice = login(client, "alice", "alice123")
    bob = login(client, "bob", "bob123")
    seen: list[list[dict]] = []
    replies = [assistant_text("第一轮回答：可以查看 VPN 指南。"), assistant_text("第二轮回答：按刚才说的做即可。")]

    def fake_chat(settings, messages):
        seen.append([dict(item) for item in messages])
        return replies.pop(0)

    monkeypatch.setattr(agent_service, "call_llm_with_tools", fake_chat)

    first = client.post("/api/agent/chat", headers=alice, json={"message": "VPN 连不上怎么办？"}).json()
    assert first["status"] == "answered" and first["thread_id"]
    thread_id = first["thread_id"]

    second = client.post(
        "/api/agent/chat",
        headers=alice,
        json={"message": "那我接下来做什么？", "thread_id": thread_id},
    ).json()
    assert second["answer"].startswith("第二轮回答")
    assert second["thread_id"] == thread_id
    contents = [m.get("content") for m in seen[1]]
    assert "VPN 连不上怎么办？" in contents
    assert "第一轮回答：可以查看 VPN 指南。" in contents
    assert contents[-1] == "那我接下来做什么？"

    # another user cannot continue alice's thread
    hijack = client.post(
        "/api/agent/chat", headers=bob, json={"message": "继续", "thread_id": thread_id}
    )
    assert hijack.status_code == 403

    bad_thread = client.post(
        "/api/agent/chat", headers=alice, json={"message": "你好", "thread_id": "bad id!"}
    )
    assert bad_thread.status_code == 422


def test_streaming_endpoint_offline_and_llm(tmp_path, monkeypatch):
    client = make_client(tmp_path, auth_required=False, seed_demo_users=False, llm_api_key="")
    upload_policy(client)

    response = client.post("/api/query/stream", json={"question": "年假有几天？"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(response.text)
    names = [name for name, _ in events]
    assert names[0] == "meta" and "delta" in names and names[-1] == "done"
    done = events[-1][1]
    assert done["mode"] == "offline_extractive" and done["citations"]
    assert "10 天" in done["answer"]
    assert done["log_id"].startswith("q_")

    # LLM streaming path with a fake generator
    def fake_stream(question, hits, settings):
        yield {"type": "delta", "text": "员工每年享有 "}
        yield {"type": "delta", "text": "10 天带薪年假 [1]。"}
        yield {
            "type": "done",
            "answer": "员工每年享有 10 天带薪年假 [1]。",
            "mode": "llm",
            "model": "stub-model",
            "warning": None,
            "input_tokens": 120,
            "output_tokens": 20,
        }

    monkeypatch.setattr(query_service, "stream_llm", fake_stream)
    client2 = make_client(tmp_path / "llm", auth_required=False, seed_demo_users=False, llm_api_key="test-key")
    upload_policy(client2)
    response2 = client2.post("/api/query/stream", json={"question": "年假有几天？"})
    events2 = parse_sse(response2.text)
    deltas = [data["text"] for name, data in events2 if name == "delta"]
    assert "".join(deltas) == "员工每年享有 10 天带薪年假 [1]。"
    done2 = events2[-1][1]
    assert done2["mode"] == "llm" and done2["input_tokens"] == 120 and done2["output_tokens"] == 20
    assert done2["stream"] is True
    logs = client2.get("/api/logs?limit=1").json()["logs"]
    assert logs[0]["mode"] == "llm" and logs[0]["input_tokens"] == 120
