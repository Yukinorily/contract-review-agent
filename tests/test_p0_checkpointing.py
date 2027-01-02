"""v1.3 P0-3: LangGraph persistent checkpointer (SqliteSaver) -- graph state
survives a simulated restart, checkpoint keys are actor:session, both graphs
persist state, and retention pruning trims old checkpoints/threads."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import checkpointing, store
from app.agent_service import run_agent
from app.config import Settings
from app.embeddings import build_embedding_provider
from app.incident_service import build_incident_graph


def make_settings(tmp_path, **overrides):
    values = {
        "db_path": tmp_path / "test.db",
        "qdrant_path": tmp_path / "qdrant",
        "qdrant_collection": "test_chunks",
        "embedding_provider": "local_hash",
        "hash_dim": 64,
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


def _alice():
    return {
        "username": "alice",
        "display_name": "张伟",
        "role": "member",
        "department": "engineering",
        "clearance": "internal",
    }


def _chat(reply: str, captured: list[list[dict]] | None = None):
    def _call(messages):
        if captured is not None:
            captured.append([dict(item) for item in messages])
        return {"content": reply, "tool_calls": [], "usage": {"input_tokens": 5, "output_tokens": 3}}

    return _call


def _checkpoint_count(path: Path, thread_id: str | None = None) -> int:
    connection = sqlite3.connect(str(path))
    try:
        if thread_id:
            return connection.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ?", (thread_id,)
            ).fetchone()[0]
        return connection.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0]
    finally:
        connection.close()


def test_agent_thread_is_persisted_as_checkpoint_and_survives_restart(tmp_path):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)
    provider = build_embedding_provider(settings)
    checkpoint_path = settings.resolved_checkpoint_db_path
    assert checkpoint_path == tmp_path / "test_checkpoints.db"

    first = run_agent(
        settings, provider, None, "第一条消息：年假怎么申请？",
        actor="alice", user=_alice(), thread_id="sess0001", chat_fn=_chat("回复一：请查看年假制度。"),
    )
    assert first["status"] == "answered"
    assert store.get_thread(settings.db_path, "sess0001") is not None
    # Canonical key is actor:session, and the checkpoint file holds the thread state.
    assert checkpointing.graph_thread_id("alice", "sess0001") == "alice:sess0001"
    assert _checkpoint_count(checkpoint_path, "alice:sess0001") >= 3

    # Simulate a process restart plus a lost agent_threads row: close pooled
    # connections and drop the row; only the LangGraph checkpoint remains.
    checkpointing.close_checkpointers()
    with store.connect(settings.db_path) as connection:
        connection.execute("DELETE FROM agent_threads WHERE thread_id = ?", ("sess0001",))

    captured: list[list[dict]] = []
    second = run_agent(
        settings, provider, None, "第二条消息：那需要谁审批？",
        actor="alice", user=_alice(), thread_id="sess0001", chat_fn=_chat("回复二：直属主管审批。", captured),
    )
    assert second["status"] == "answered"
    assert captured, "chat_fn was not called"
    history_text = " ".join(str(message.get("content") or "") for message in captured[0])
    assert "第一条消息" in history_text and "回复一" in history_text
    assert "第二条消息" in history_text
    assert _checkpoint_count(checkpoint_path, "alice:sess0001") > 3

    # Checkpoints are namespaced per actor: even with the DB thread row gone,
    # bob reusing the same session id must not read alice's checkpoint history.
    with store.connect(settings.db_path) as connection:
        connection.execute("DELETE FROM agent_threads WHERE thread_id = ?", ("sess0001",))
    bob_captured: list[list[dict]] = []
    bob = {
        "username": "bob",
        "display_name": "李娜",
        "role": "member",
        "department": "hr",
        "clearance": "internal",
    }
    run_agent(
        settings, provider, None, "你好，我是 bob",
        actor="bob", user=bob, thread_id="sess0001", chat_fn=_chat("你好 bob", bob_captured),
    )
    bob_text = " ".join(str(message.get("content") or "") for message in bob_captured[0])
    assert "第一条消息" not in bob_text
    assert _checkpoint_count(checkpoint_path, "bob:sess0001") >= 1
    checkpointing.close_checkpointers()


def test_incident_graph_uses_sqlite_checkpointer(tmp_path):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)
    checkpointer = checkpointing.get_checkpointer(settings)
    config = checkpointing.checkpoint_config(settings, "alice", "inc00001", recursion_limit=30)
    diagnose_called = {"n": 0}

    def diagnose(ctx):
        diagnose_called["n"] += 1
        return {"hypotheses": []}

    graph = build_incident_graph(
        settings,
        None,
        None,
        "alice",
        "你好",
        chat_fn=_chat("你好，请描述服务与现象。"),
        diagnose_fn=diagnose,
        thread_id="inc00001",
        checkpointer=checkpointer,
    )
    final = graph.invoke(
        {"messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "你好"}], "status": "running"},
        config=config,
        durability="sync",
    )
    assert final["status"] == "answered"
    assert diagnose_called["n"] == 0
    assert _checkpoint_count(settings.resolved_checkpoint_db_path, "alice:inc00001") >= 1
    values = checkpointing.load_checkpoint_values(settings, "alice", "inc00001")
    assert values and values.get("answer")
    checkpointing.close_checkpointers()


def test_prune_checkpoints_trims_keep_latest_and_expires_old_threads(tmp_path):
    settings = make_settings(tmp_path)
    store.init_db(settings.db_path)
    provider = build_embedding_provider(settings)
    for index in range(3):
        run_agent(
            settings, provider, None, f"消息 {index}",
            actor="alice", user=_alice(), thread_id="sess0001", chat_fn=_chat(f"回复 {index}"),
        )
    path = settings.resolved_checkpoint_db_path
    total_before = _checkpoint_count(path, "alice:sess0001")
    assert total_before > 3

    trimmed = checkpointing.prune_checkpoints(settings, keep_latest=3, retention_days=30)
    assert trimmed["deleted_checkpoints"] == total_before - 3
    assert _checkpoint_count(path, "alice:sess0001") == 3
    # The newest state is still readable after trimming.
    assert checkpointing.load_checkpoint_values(settings, "alice", "sess0001") is not None

    # Advancing the clock beyond retention deletes the whole thread.
    expired = checkpointing.prune_checkpoints(
        settings, retention_days=30, keep_latest=3, now=datetime.now(timezone.utc) + timedelta(days=60)
    )
    assert expired["deleted_threads"] == 1
    assert _checkpoint_count(path, "alice:sess0001") == 0
    checkpointing.close_checkpointers()
