"""LangGraph persistent checkpointing (v1.3, P0-3).

Both LangGraph graphs (the tool-calling Agent and the incident copilot) are
compiled with an official ``SqliteSaver`` backed by a dedicated SQLite file
(``settings.resolved_checkpoint_db_path``). Graph state is therefore written on
every super-step (``durability="sync"``), survives process restarts, and can be
inspected or resumed by a different process.

Thread convention: API callers pass a session ``thread_id``; the graph
checkpoint key is ``<actor>:<session>`` so checkpoints are namespaced per user
and two users cannot collide on the same session id.

Retention: ``prune_checkpoints`` drops threads idle for longer than
``checkpoint_retention_days`` and keeps at most ``checkpoint_keep_latest``
checkpoints per thread; it runs during startup/maintenance housekeeping.
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver

from .config import Settings

_CACHE: dict[str, SqliteSaver] = {}
_CONNS: dict[str, sqlite3.Connection] = {}
_LOCK = threading.Lock()


def _key(settings: Settings) -> str:
    return str(Path(settings.resolved_checkpoint_db_path).resolve())


def get_checkpointer(settings: Settings) -> SqliteSaver:
    """Return a cached ``SqliteSaver`` for this settings' checkpoint DB."""
    key = _key(settings)
    with _LOCK:
        saver = _CACHE.get(key)
        if saver is not None:
            return saver
        path = Path(settings.resolved_checkpoint_db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(path), check_same_thread=False, timeout=15)
        connection.execute("PRAGMA busy_timeout = 15000")
        saver = SqliteSaver(connection)
        saver.setup()
        _CACHE[key] = saver
        _CONNS[key] = connection
        return saver


def close_checkpointers() -> None:
    """Close cached checkpoint connections (used by tests to release files)."""
    with _LOCK:
        connections = list(_CONNS.values())
        _CONNS.clear()
        _CACHE.clear()
    for connection in connections:
        try:
            connection.close()
        except sqlite3.Error:
            pass


def graph_thread_id(actor: str, thread_id: str) -> str:
    """Canonical checkpoint thread key: ``<actor>:<session>``."""
    safe_actor = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in str(actor or "demo-user"))[:40] or "demo-user"
    safe_thread = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(thread_id or "default"))[:64] or "default"
    return f"{safe_actor}:{safe_thread}"


def checkpoint_config(
    settings: Settings,
    actor: str,
    thread_id: str,
    *,
    recursion_limit: int | None = None,
) -> dict:
    config: dict = {"configurable": {"thread_id": graph_thread_id(actor, thread_id)}}
    if recursion_limit is not None:
        config["recursion_limit"] = int(recursion_limit)
    return config


def load_checkpoint_values(settings: Settings, actor: str, thread_id: str) -> dict | None:
    """Return the latest checkpointed state values for this thread, if any."""
    if not thread_id:
        return None
    saver = get_checkpointer(settings)
    config = {"configurable": {"thread_id": graph_thread_id(actor, thread_id)}}
    try:
        checkpoint = saver.get_tuple(config)
    except Exception:  # noqa: BLE001 - corrupt/missing checkpoint must not break chat
        return None
    if checkpoint is None:
        return None
    values = (checkpoint.checkpoint or {}).get("channel_values") or {}
    return values if isinstance(values, dict) else None


def _parse_ts(raw) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None


def prune_checkpoints(
    settings: Settings,
    *,
    retention_days: int | None = None,
    keep_latest: int | None = None,
    now: datetime | None = None,
) -> dict:
    """Delete stale checkpoint threads and trim excess checkpoints per thread."""
    path = Path(settings.resolved_checkpoint_db_path)
    if not path.exists():
        return {"threads": 0, "deleted_threads": 0, "deleted_checkpoints": 0}
    job_retention = max(1, int(retention_days or settings.checkpoint_retention_days))
    keep = max(2, int(keep_latest or settings.checkpoint_keep_latest))
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=job_retention)
    saver = get_checkpointer(settings)
    connection = _CONNS.get(_key(settings))

    entries: dict[str, list[tuple[str, datetime | None]]] = {}
    for item in saver.list(None):
        configurable = (item.config or {}).get("configurable") or {}
        thread = configurable.get("thread_id")
        checkpoint_id = configurable.get("checkpoint_id")
        if not thread or not checkpoint_id:
            continue
        entries.setdefault(thread, []).append((str(checkpoint_id), _parse_ts((item.checkpoint or {}).get("ts"))))

    deleted_threads = 0
    deleted_checkpoints = 0
    for thread, records in entries.items():
        records.sort(key=lambda pair: pair[0])
        newest_ts = records[-1][1]
        if newest_ts is not None and newest_ts < cutoff:
            saver.delete_thread(thread)
            deleted_threads += 1
            continue
        excess = len(records) - keep
        if excess > 0 and connection is not None:
            for checkpoint_id, _ in records[:excess]:
                connection.execute(
                    "DELETE FROM writes WHERE thread_id = ? AND checkpoint_id = ?", (thread, checkpoint_id)
                )
                connection.execute(
                    "DELETE FROM checkpoints WHERE thread_id = ? AND checkpoint_id = ?",
                    (thread, checkpoint_id),
                )
            connection.commit()
            deleted_checkpoints += excess
    return {
        "threads": len(entries),
        "deleted_threads": deleted_threads,
        "deleted_checkpoints": deleted_checkpoints,
    }
