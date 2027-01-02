"""SQLite persistence for documents, chunks and index metadata (stdlib only)."""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import redact_logs

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    mime TEXT,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL UNIQUE,
    num_chunks INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    department TEXT NOT NULL DEFAULT 'general',
    classification TEXT NOT NULL DEFAULT 'internal',
    uploaded_by TEXT NOT NULL DEFAULT 'system'
);
CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    content TEXT NOT NULL,
    page INTEGER,
    section TEXT,
    section_path TEXT NOT NULL DEFAULT '',
    parent_id INTEGER,
    char_count INTEGER NOT NULL DEFAULT 0,
    tokens_json TEXT NOT NULL,
    vector_json TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_chunks_doc_id ON chunks(doc_id);
CREATE TABLE IF NOT EXISTS chunk_parents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    parent_index INTEGER NOT NULL,
    content TEXT NOT NULL,
    page INTEGER,
    section TEXT,
    section_path TEXT NOT NULL DEFAULT '',
    char_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(doc_id, parent_index)
);
CREATE INDEX IF NOT EXISTS idx_chunk_parents_doc ON chunk_parents(doc_id);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    priority TEXT NOT NULL DEFAULT 'P2',
    status TEXT NOT NULL DEFAULT 'open',
    requester TEXT NOT NULL DEFAULT 'demo-user',
    created_at TEXT NOT NULL,
    department TEXT NOT NULL DEFAULT 'engineering'
);
CREATE TABLE IF NOT EXISTS pending_actions (
    id TEXT PRIMARY KEY,
    tool TEXT NOT NULL,
    args_json TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'demo-user',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    result_json TEXT,
    thread_id TEXT,
    tool_call_id TEXT
);
CREATE TABLE IF NOT EXISTS agent_threads (
    thread_id TEXT PRIMARY KEY,
    actor TEXT NOT NULL,
    messages_json TEXT NOT NULL,
    citations_json TEXT NOT NULL DEFAULT '[]',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    pending_id TEXT,
    status TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS incident_runs (
    id TEXT PRIMARY KEY,
    thread_id TEXT,
    actor TEXT NOT NULL,
    question TEXT NOT NULL,
    service TEXT,
    scenario TEXT,
    status TEXT NOT NULL,
    severity TEXT,
    summary TEXT,
    diagnosis_json TEXT,
    evidence_json TEXT,
    tool_trace_json TEXT,
    citations_json TEXT,
    model TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    steps INTEGER NOT NULL DEFAULT 0,
    tool_calls_used INTEGER NOT NULL DEFAULT 0,
    latency_ms REAL NOT NULL DEFAULT 0,
    prompt_version TEXT,
    warning TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_incident_runs_created ON incident_runs(created_at);
CREATE INDEX IF NOT EXISTS idx_incident_runs_actor ON incident_runs(actor);
CREATE TABLE IF NOT EXISTS users (
    username TEXT PRIMARY KEY,
    password_hash TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'member',
    department TEXT NOT NULL DEFAULT 'general',
    clearance TEXT NOT NULL DEFAULT 'internal',
    active INTEGER NOT NULL DEFAULT 1,
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    password_changed_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'demo-user',
    action TEXT NOT NULL,
    payload_json TEXT,
    outcome TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS query_logs (
    id TEXT PRIMARY KEY,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'demo-user',
    prompt_version TEXT,
    question TEXT NOT NULL,
    mode TEXT,
    status TEXT,
    model TEXT,
    embedding_model TEXT,
    latency_ms REAL NOT NULL DEFAULT 0,
    retrieval_ms REAL,
    generation_ms REAL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'CNY',
    steps INTEGER NOT NULL DEFAULT 0,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    citations_count INTEGER NOT NULL DEFAULT 0,
    warning TEXT,
    feedback TEXT,
    feedback_comment TEXT,
    meta_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_query_logs_ts ON query_logs(ts);
CREATE INDEX IF NOT EXISTS idx_query_logs_kind ON query_logs(kind);
CREATE TABLE IF NOT EXISTS contracts (
    id TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    contract_type TEXT NOT NULL DEFAULT 'purchase_service',
    stance TEXT NOT NULL DEFAULT 'party_a',
    department TEXT NOT NULL DEFAULT 'general',
    classification TEXT NOT NULL DEFAULT 'internal',
    uploaded_by TEXT NOT NULL DEFAULT 'system',
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    page_count INTEGER NOT NULL DEFAULT 1,
    clause_count INTEGER NOT NULL DEFAULT 0,
    parse_mode TEXT NOT NULL DEFAULT 'clause',
    full_text TEXT NOT NULL,
    previous_contract_id TEXT,
    tracked_changes INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_contracts_created ON contracts(created_at);
CREATE TABLE IF NOT EXISTS contract_clauses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contract_id TEXT NOT NULL,
    clause_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    heading TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    page INTEGER,
    char_start INTEGER NOT NULL DEFAULT 0,
    char_end INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_contract_clauses_contract ON contract_clauses(contract_id);
CREATE TABLE IF NOT EXISTS contract_reviews (
    id TEXT PRIMARY KEY,
    contract_id TEXT NOT NULL,
    playbook_version TEXT NOT NULL,
    prompt_version TEXT,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    model TEXT,
    latency_ms REAL NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost REAL NOT NULL DEFAULT 0,
    currency TEXT NOT NULL DEFAULT 'CNY',
    warning TEXT,
    dropped_unverified INTEGER NOT NULL DEFAULT 0,
    dropped_invalid INTEGER NOT NULL DEFAULT 0,
    dropped_validator INTEGER NOT NULL DEFAULT 0,
    pii_redacted INTEGER NOT NULL DEFAULT 0,
    validator_applied INTEGER NOT NULL DEFAULT 0,
    cache_key TEXT,
    log_id TEXT,
    created_by TEXT NOT NULL DEFAULT 'system',
    created_at TEXT NOT NULL,
    meta_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_contract_reviews_contract ON contract_reviews(contract_id);
CREATE TABLE IF NOT EXISTS contract_findings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id TEXT NOT NULL,
    contract_id TEXT NOT NULL,
    rule_id TEXT NOT NULL,
    rule_title TEXT NOT NULL DEFAULT '',
    severity TEXT NOT NULL DEFAULT 'medium',
    category TEXT NOT NULL DEFAULT 'semantic',
    clause_id TEXT,
    heading TEXT,
    quote TEXT NOT NULL DEFAULT '',
    issue TEXT NOT NULL DEFAULT '',
    suggestion TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL DEFAULT 'comment',
    replacement_text TEXT NOT NULL DEFAULT '',
    negotiation_tier TEXT NOT NULL DEFAULT 'tradeable',
    confidence REAL NOT NULL DEFAULT 0.5,
    source TEXT NOT NULL DEFAULT 'llm',
    decision TEXT NOT NULL DEFAULT 'pending',
    decision_note TEXT,
    decided_by TEXT,
    decided_at TEXT,
    meta_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_contract_findings_review ON contract_findings(review_id);
CREATE INDEX IF NOT EXISTS idx_contract_findings_contract ON contract_findings(contract_id);
CREATE TABLE IF NOT EXISTS contract_review_jobs (
    id TEXT PRIMARY KEY,
    contract_id TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'system',
    status TEXT NOT NULL DEFAULT 'queued',
    stage TEXT NOT NULL DEFAULT 'queued',
    progress INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    force INTEGER NOT NULL DEFAULT 0,
    review_id TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_contract_review_jobs_contract ON contract_review_jobs(contract_id);
CREATE TABLE IF NOT EXISTS workflow_runs (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    workflow_version TEXT NOT NULL DEFAULT '',
    definition_hash TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    input_json TEXT NOT NULL DEFAULT '{}',
    context_json TEXT NOT NULL DEFAULT '{}',
    current_node TEXT,
    waiting_node TEXT,
    error TEXT,
    created_by TEXT NOT NULL DEFAULT 'system',
    idempotency_key TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_workflow_runs_created ON workflow_runs(created_at);
CREATE INDEX IF NOT EXISTS idx_workflow_runs_workflow ON workflow_runs(workflow_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_workflow_runs_idem ON workflow_runs(idempotency_key)
    WHERE idempotency_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS workflow_steps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    node_type TEXT NOT NULL DEFAULT 'task',
    title TEXT NOT NULL DEFAULT '',
    seq INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    input_json TEXT NOT NULL DEFAULT '{}',
    output_json TEXT,
    error TEXT,
    idempotency_key TEXT,
    approval_json TEXT,
    started_at TEXT,
    finished_at TEXT,
    duration_ms REAL NOT NULL DEFAULT 0,
    UNIQUE(run_id, node_id)
);
CREATE INDEX IF NOT EXISTS idx_workflow_steps_run ON workflow_steps(run_id);
CREATE TABLE IF NOT EXISTS workflow_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    type TEXT NOT NULL,
    node_id TEXT,
    payload_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_workflow_events_run ON workflow_events(run_id);
CREATE TABLE IF NOT EXISTS workflow_effects (
    key TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    result_json TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workflow_effects_run ON workflow_effects(run_id);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'queued',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    run_after TEXT NOT NULL,
    lease_until TEXT,
    lease_owner TEXT,
    idempotency_key TEXT,
    result_json TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, run_after);
CREATE INDEX IF NOT EXISTS idx_jobs_kind ON jobs(kind, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idem ON jobs(idempotency_key)
    WHERE idempotency_key IS NOT NULL;
CREATE TABLE IF NOT EXISTS deploy_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    service TEXT NOT NULL,
    version TEXT NOT NULL DEFAULT '',
    commit_sha TEXT NOT NULL DEFAULT '',
    environment TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'success',
    title TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    rollback_plan TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '',
    occurred_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deploy_events_service_time ON deploy_events(service, occurred_at);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(db_path), timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _ensure_column(connection: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    existing = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def init_db(db_path: Path) -> None:
    with connect(db_path) as connection:
        connection.executescript(SCHEMA)
        # Lightweight in-place migrations for databases created by earlier versions.
        _ensure_column(connection, "documents", "department", "TEXT NOT NULL DEFAULT 'general'")
        _ensure_column(connection, "documents", "classification", "TEXT NOT NULL DEFAULT 'internal'")
        _ensure_column(connection, "documents", "uploaded_by", "TEXT NOT NULL DEFAULT 'system'")
        _ensure_column(connection, "tickets", "department", "TEXT NOT NULL DEFAULT 'engineering'")
        _ensure_column(connection, "pending_actions", "thread_id", "TEXT")
        _ensure_column(connection, "pending_actions", "tool_call_id", "TEXT")
        _ensure_column(connection, "agent_threads", "evidence_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(connection, "incident_runs", "scenario", "TEXT")
        # v1.0 contract review migrations
        _ensure_column(connection, "contracts", "previous_contract_id", "TEXT")
        _ensure_column(connection, "contracts", "tracked_changes", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(connection, "contract_reviews", "dropped_invalid", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(connection, "contract_reviews", "dropped_validator", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(connection, "contract_reviews", "pii_redacted", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(connection, "contract_reviews", "validator_applied", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(connection, "contract_reviews", "cache_key", "TEXT")
        _ensure_column(connection, "contract_findings", "action", "TEXT NOT NULL DEFAULT 'comment'")
        _ensure_column(connection, "contract_findings", "replacement_text", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(connection, "contract_findings", "negotiation_tier", "TEXT NOT NULL DEFAULT 'tradeable'")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_contract_reviews_cache ON contract_reviews(cache_key)")
        # v1.3 P0-4 account baseline migrations
        _ensure_column(connection, "chunks", "section_path", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(connection, "chunks", "parent_id", "INTEGER")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_chunks_parent ON chunks(parent_id)")
        _ensure_column(connection, "users", "failed_attempts", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(connection, "users", "locked_until", "TEXT")
        _ensure_column(connection, "users", "password_changed_at", "TEXT")


def get_meta(db_path: Path, key: str) -> str | None:
    with connect(db_path) as connection:
        row = connection.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(db_path: Path, key: str, value: str) -> None:
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def list_documents(
    db_path: Path,
    *,
    departments: list[str] | None = None,
    classifications: list[str] | None = None,
) -> list[dict]:
    """List documents, optionally limited to visible departments/classifications."""
    clauses: list[str] = []
    params: list = []
    if departments is not None:
        if not departments:
            return []
        clauses.append(f"department IN ({', '.join('?' for _ in departments)})")
        params.extend(departments)
    if classifications is not None:
        if not classifications:
            return []
        clauses.append(f"classification IN ({', '.join('?' for _ in classifications)})")
        params.extend(classifications)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT id, filename, mime, size_bytes, sha256, num_chunks, created_at, "
            "department, classification, uploaded_by "
            f"FROM documents {where}ORDER BY created_at DESC, id DESC",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def get_document(db_path: Path, doc_id: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    return dict(row) if row else None


def get_document_by_sha(db_path: Path, sha256: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute("SELECT * FROM documents WHERE sha256 = ?", (sha256,)).fetchone()
    return dict(row) if row else None


def insert_document(
    db_path: Path,
    document: dict,
    chunks: list[dict],
    parents: list[dict] | None = None,
) -> tuple[list[int], dict[int, int]]:
    """Insert a document, its parent chunks and child chunks.

    Returns ``(child_chunk_ids, {parent_index: parent_row_id})`` so the ingest
    pipeline can attach real parent ids to Qdrant payloads after the insert.
    """
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO documents (id, filename, mime, size_bytes, sha256, num_chunks, created_at, "
            "department, classification, uploaded_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                document["id"],
                document["filename"],
                document["mime"],
                document["size_bytes"],
                document["sha256"],
                document["num_chunks"],
                document["created_at"],
                document.get("department") or "general",
                document.get("classification") or "internal",
                document.get("uploaded_by") or "system",
            ),
        )
        parent_ids: dict[int, int] = {}
        for parent in parents or []:
            cursor = connection.execute(
                "INSERT INTO chunk_parents (doc_id, parent_index, content, page, section, section_path, char_count) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    document["id"],
                    int(parent.get("parent_index") or 0),
                    parent["content"],
                    parent.get("page"),
                    parent.get("section"),
                    parent.get("section_path") or "",
                    int(parent.get("char_count") or 0),
                ),
            )
            parent_ids[int(parent.get("parent_index") or 0)] = int(cursor.lastrowid)
        connection.executemany(
            "INSERT INTO chunks (doc_id, chunk_index, content, page, section, section_path, parent_id, char_count, tokens_json, vector_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    chunk["doc_id"],
                    chunk["chunk_index"],
                    chunk["content"],
                    chunk["page"],
                    chunk["section"],
                    chunk.get("section_path") or "",
                    parent_ids.get(int(chunk["parent_index"])) if chunk.get("parent_index") is not None else None,
                    chunk["char_count"],
                    json.dumps(chunk["tokens"], ensure_ascii=False),
                    "[]",
                )
                for chunk in chunks
            ],
        )
        rows = connection.execute(
            "SELECT id FROM chunks WHERE doc_id = ? ORDER BY chunk_index", (document["id"],)
        ).fetchall()
    return [int(row["id"]) for row in rows], parent_ids


def delete_document(db_path: Path, doc_id: str) -> bool:
    with connect(db_path) as connection:
        connection.execute("DELETE FROM chunks WHERE doc_id = ?", (doc_id,))
        cursor = connection.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
        return cursor.rowcount > 0


def fetch_all_chunks(db_path: Path) -> list[dict]:
    """Load chunks for BM25 and result assembly (fine for small and medium corpora)."""
    return fetch_chunks(db_path)


def fetch_chunks(
    db_path: Path,
    *,
    departments: list[str] | None = None,
    classifications: list[str] | None = None,
) -> list[dict]:
    """Load chunks joined with document ACL columns, optionally filtered.

    The BM25 side must be restricted to the same visible set as Qdrant, otherwise
    restricted documents could still leak through lexical retrieval.
    """
    clauses: list[str] = []
    params: list = []
    if departments is not None:
        if not departments:
            return []
        clauses.append(f"d.department IN ({', '.join('?' for _ in departments)})")
        params.extend(departments)
    if classifications is not None:
        if not classifications:
            return []
        clauses.append(f"d.classification IN ({', '.join('?' for _ in classifications)})")
        params.extend(classifications)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT c.id, c.doc_id, c.chunk_index, c.content, c.page, c.section, c.section_path, c.parent_id, "
            "c.tokens_json, d.filename, d.department, d.classification, d.uploaded_by "
            "FROM chunks c JOIN documents d ON d.id = c.doc_id "
            f"{where}ORDER BY c.id",
            params,
        ).fetchall()
    chunks: list[dict] = []
    for row in rows:
        item = dict(row)
        item["id"] = int(item["id"])
        item["tokens"] = json.loads(item.pop("tokens_json"))
        chunks.append(item)
    return chunks


def corpus_stats(db_path: Path) -> dict:
    with connect(db_path) as connection:
        documents = connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
        chunks = connection.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    return {"documents": documents, "chunks": chunks}


# --------------------------------------------------------------------------
# v0.4 Agent tables: demo tickets, human-confirmation pending actions, audit
# --------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


DEMO_TICKETS = [
    {
        "id": "INC-1001",
        "title": "VPN 无法连接（远程办公）",
        "description": "员工反馈在家连接 VPN 时提示 MFA 超时，已尝试重启客户端。",
        "priority": "P2",
        "status": "open",
        "requester": "张伟",
    },
    {
        "id": "INC-1002",
        "title": "生产发布后接口延迟升高",
        "description": "灰度 5% 后 P95 延迟从 180ms 升至 420ms，等待回滚决策。",
        "priority": "P1",
        "status": "in_progress",
        "requester": "李娜",
    },
    {
        "id": "INC-1003",
        "title": "代码仓库写权限申请被退回",
        "description": "缺少直属主管审批，需要补充审批后重新提交。",
        "priority": "P3",
        "status": "closed",
        "requester": "王强",
    },
]


def seed_demo_tickets(db_path: Path) -> None:
    """Insert demo tickets only when the tickets table is empty."""
    with connect(db_path) as connection:
        existing = connection.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
        if existing:
            return
        now = _iso(_now())
        connection.executemany(
            "INSERT INTO tickets (id, title, description, priority, status, requester, created_at, department) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    item["id"],
                    item["title"],
                    item["description"],
                    item["priority"],
                    item["status"],
                    item["requester"],
                    now,
                    item.get("department") or "engineering",
                )
                for item in DEMO_TICKETS
            ],
        )


def list_tickets(
    db_path: Path,
    limit: int = 50,
    *,
    departments: list[str] | None = None,
) -> list[dict]:
    clauses: list[str] = []
    params: list = []
    if departments is not None:
        if not departments:
            return []
        clauses.append(f"department IN ({', '.join('?' for _ in departments)})")
        params.extend(departments)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    params.append(max(1, int(limit)))
    with connect(db_path) as connection:
        rows = connection.execute(
            f"SELECT * FROM tickets {where}ORDER BY created_at DESC, id DESC LIMIT ?", params
        ).fetchall()
    return [dict(row) for row in rows]


def get_ticket(db_path: Path, ticket_id: str) -> dict | None:
    ticket_id = str(ticket_id or "").strip().upper()
    if not ticket_id:
        return None
    with connect(db_path) as connection:
        row = connection.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    return dict(row) if row else None


def _insert_ticket(
    connection: sqlite3.Connection,
    *,
    title: str,
    description: str = "",
    priority: str = "P2",
    requester: str = "demo-user",
    department: str = "engineering",
) -> dict:
    title = str(title or "").strip()
    if not title:
        raise ValueError("工单标题不能为空")
    if len(title) > 120:
        raise ValueError("工单标题不能超过 120 字")
    description = str(description or "").strip()
    if len(description) > 2000:
        raise ValueError("工单描述不能超过 2000 字")
    priority = str(priority or "P2").strip().upper()
    if priority not in {"P1", "P2", "P3"}:
        raise ValueError("工单优先级只能是 P1 / P2 / P3")
    requester = str(requester or "demo-user").strip()[:60] or "demo-user"
    department = str(department or "engineering").strip().lower()[:32] or "engineering"

    row = connection.execute(
        "SELECT MAX(CAST(SUBSTR(id, 5) AS INTEGER)) AS n FROM tickets WHERE id LIKE 'INC-%'"
    ).fetchone()
    next_number = max(int(row["n"] or 0), 1000) + 1
    ticket = {
        "id": f"INC-{next_number}",
        "title": title,
        "description": description,
        "priority": priority,
        "status": "open",
        "requester": requester,
        "created_at": _iso(_now()),
        "department": department,
    }
    connection.execute(
        "INSERT INTO tickets (id, title, description, priority, status, requester, created_at, department) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            ticket["id"],
            ticket["title"],
            ticket["description"],
            ticket["priority"],
            ticket["status"],
            ticket["requester"],
            ticket["created_at"],
            ticket["department"],
        ),
    )
    return ticket


def create_ticket(
    db_path: Path,
    *,
    title: str,
    description: str = "",
    priority: str = "P2",
    requester: str = "demo-user",
    department: str = "engineering",
) -> dict:
    """Direct ticket creation (used by confirmation flow and tests)."""
    with connect(db_path) as connection:
        ticket = _insert_ticket(
            connection,
            title=title,
            description=description,
            priority=priority,
            requester=requester,
            department=department,
        )
    return ticket


def _audit_in_connection(
    connection: sqlite3.Connection,
    actor: str,
    action: str,
    payload: dict | None,
    outcome: str,
) -> None:
    connection.execute(
        "INSERT INTO audit_log (ts, actor, action, payload_json, outcome) VALUES (?, ?, ?, ?, ?)",
        (
            _iso(_now()),
            (actor or "demo-user")[:60],
            action,
            json.dumps(redact_logs.scrub_value(payload or {}), ensure_ascii=False),
            outcome,
        ),
    )


def audit(db_path: Path, actor: str, action: str, payload: dict | None, outcome: str) -> None:
    with connect(db_path) as connection:
        _audit_in_connection(connection, actor, action, payload, outcome)


def list_audit(db_path: Path, limit: int = 50) -> list[dict]:
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (max(1, int(limit)),)
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        try:
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
        except ValueError:
            item["payload"] = {}
            item.pop("payload_json", None)
        items.append(item)
    return items


def create_pending_action(
    db_path: Path,
    *,
    tool: str,
    args: dict,
    actor: str = "demo-user",
    ttl_seconds: int = 600,
    thread_id: str | None = None,
    tool_call_id: str | None = None,
) -> dict:
    """Persist a write action awaiting explicit human confirmation (never executed yet)."""
    now = _now()
    pending = {
        "id": f"conf_{uuid.uuid4().hex[:16]}",
        "tool": tool,
        "args": args,
        "actor": (actor or "demo-user")[:60],
        "status": "pending",
        "created_at": _iso(now),
        "expires_at": _iso(now + timedelta(seconds=max(30, int(ttl_seconds)))),
        "thread_id": thread_id,
        "tool_call_id": tool_call_id,
    }
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO pending_actions "
            "(id, tool, args_json, actor, status, created_at, expires_at, thread_id, tool_call_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                pending["id"],
                pending["tool"],
                json.dumps(args, ensure_ascii=False),
                pending["actor"],
                pending["status"],
                pending["created_at"],
                pending["expires_at"],
                pending.get("thread_id"),
                pending.get("tool_call_id"),
            ),
        )
    return pending


def get_pending_action(db_path: Path, confirmation_id: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM pending_actions WHERE id = ?", (confirmation_id,)
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    item["args"] = json.loads(item.pop("args_json"))
    result_json = item.pop("result_json")
    item["result"] = json.loads(result_json) if result_json else None
    return item


def confirm_action(
    db_path: Path,
    confirmation_id: str,
    approve: bool,
    actor: str | None = None,
) -> dict:
    """Approve or reject a pending write action exactly once (idempotent on re-read)."""
    confirmation_id = str(confirmation_id or "").strip()
    now = _now()
    with connect(db_path) as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM pending_actions WHERE id = ?", (confirmation_id,)
        ).fetchone()
        if row is None:
            return {"status": "not_found", "id": confirmation_id}
        action = dict(row)
        status = action["status"]
        if status == "approved":
            result = json.loads(action["result_json"]) if action["result_json"] else None
            return {
                "status": "already_approved",
                "id": confirmation_id,
                "tool": action["tool"],
                "result": result,
                "ticket": (result or {}).get("ticket"),
                "thread_id": action.get("thread_id"),
                "tool_call_id": action.get("tool_call_id"),
                "action_actor": action.get("actor"),
            }
        if status in {"rejected", "expired", "expired"}:
            return {
                "status": status,
                "id": confirmation_id,
                "tool": action["tool"],
                "thread_id": action.get("thread_id"),
                "tool_call_id": action.get("tool_call_id"),
                "action_actor": action.get("actor"),
            }
        if now > datetime.fromisoformat(action["expires_at"]):
            connection.execute(
                "UPDATE pending_actions SET status = 'expired' WHERE id = ?", (confirmation_id,)
            )
            _audit_in_connection(
                connection,
                actor or action["actor"],
                "confirm_action",
                {"confirmation_id": confirmation_id, "approve": approve},
                "expired",
            )
            return {
                "status": "expired",
                "id": confirmation_id,
                "tool": action["tool"],
                "thread_id": action.get("thread_id"),
                "tool_call_id": action.get("tool_call_id"),
                "action_actor": action.get("actor"),
            }

        conf_actor = (actor or action["actor"] or "demo-user")[:60]
        if not approve:
            connection.execute(
                "UPDATE pending_actions SET status = 'rejected' WHERE id = ?", (confirmation_id,)
            )
            _audit_in_connection(
                connection,
                conf_actor,
                "confirm_action",
                {"confirmation_id": confirmation_id, "tool": action["tool"], "approve": False},
                "rejected",
            )
            return {
                "status": "rejected",
                "id": confirmation_id,
                "tool": action["tool"],
                "thread_id": action.get("thread_id"),
                "tool_call_id": action.get("tool_call_id"),
                "action_actor": action.get("actor"),
            }

        args = json.loads(action["args_json"])
        if action["tool"] != "create_ticket":
            connection.execute(
                "UPDATE pending_actions SET status = 'rejected' WHERE id = ?", (confirmation_id,)
            )
            _audit_in_connection(
                connection,
                conf_actor,
                "confirm_action",
                {"confirmation_id": confirmation_id, "tool": action["tool"], "approve": True},
                "unsupported_tool",
            )
            return {
                "status": "unsupported_tool",
                "id": confirmation_id,
                "tool": action["tool"],
            }
        ticket = _insert_ticket(
            connection,
            title=args.get("title", ""),
            description=args.get("description", ""),
            priority=args.get("priority", "P2"),
            requester=action["actor"],
            department=args.get("department", "engineering"),
        )
        result = {"ticket": ticket}
        connection.execute(
            "UPDATE pending_actions SET status = 'approved', result_json = ? WHERE id = ?",
            (json.dumps(result, ensure_ascii=False), confirmation_id),
        )
        _audit_in_connection(
            connection,
            conf_actor,
            "create_ticket",
            {"confirmation_id": confirmation_id, "args": args},
            f"approved:{ticket['id']}",
        )
        return {
            "status": "approved",
            "id": confirmation_id,
            "tool": action["tool"],
            "result": result,
            "ticket": ticket,
            "thread_id": action.get("thread_id"),
            "tool_call_id": action.get("tool_call_id"),
            "action_actor": action.get("actor"),
        }


# --------------------------------------------------------------------------
# v0.4.1 engineering: query logs, token/cost accounting, user feedback, stats
# --------------------------------------------------------------------------

_QLOG_COLUMNS = (
    "id", "ts", "kind", "actor", "prompt_version", "question", "mode", "status",
    "model", "embedding_model", "latency_ms", "retrieval_ms", "generation_ms",
    "input_tokens", "output_tokens", "cost", "currency", "steps", "tool_calls",
    "citations_count", "warning", "feedback", "feedback_comment", "meta_json",
)


def insert_query_log(db_path: Path, entry: dict) -> str:
    log_id = "q_" + uuid.uuid4().hex[:16]
    values = {
        "id": log_id,
        "ts": _iso(_now()),
        "kind": entry.get("kind") or "rag",
        "actor": (entry.get("actor") or "demo-user")[:60],
        "prompt_version": entry.get("prompt_version"),
        "question": redact_logs.scrub_text(str(entry.get("question") or ""))[:500],
        "mode": entry.get("mode"),
        "status": entry.get("status"),
        "model": entry.get("model"),
        "embedding_model": entry.get("embedding_model"),
        "latency_ms": float(entry.get("latency_ms") or 0.0),
        "retrieval_ms": entry.get("retrieval_ms"),
        "generation_ms": entry.get("generation_ms"),
        "input_tokens": int(entry.get("input_tokens") or 0),
        "output_tokens": int(entry.get("output_tokens") or 0),
        "cost": float(entry.get("cost") or 0.0),
        "currency": entry.get("currency") or "CNY",
        "steps": int(entry.get("steps") or 0),
        "tool_calls": int(entry.get("tool_calls") or 0),
        "citations_count": int(entry.get("citations_count") or 0),
        "warning": (redact_logs.scrub_text(str(entry["warning"]))[:500] if entry.get("warning") else None),
        "feedback": None,
        "feedback_comment": None,
        "meta_json": json.dumps(redact_logs.scrub_value(entry.get("meta") or {}), ensure_ascii=False),
    }
    placeholders = ", ".join("?" for _ in _QLOG_COLUMNS)
    with connect(db_path) as connection:
        connection.execute(
            f"INSERT INTO query_logs ({', '.join(_QLOG_COLUMNS)}) VALUES ({placeholders})",
            tuple(values[column] for column in _QLOG_COLUMNS),
        )
    return log_id


def _decode_query_log(row: sqlite3.Row) -> dict:
    item = dict(row)
    meta_json = item.pop("meta_json", None)
    try:
        item["meta"] = json.loads(meta_json) if meta_json else {}
    except ValueError:
        item["meta"] = {}
    return item


def get_query_log(db_path: Path, log_id: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute("SELECT * FROM query_logs WHERE id = ?", (log_id,)).fetchone()
    return _decode_query_log(row) if row else None


def list_query_logs(db_path: Path, limit: int = 20) -> list[dict]:
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT * FROM query_logs ORDER BY ts DESC, id DESC LIMIT ?", (max(1, int(limit)),)
        ).fetchall()
    return [_decode_query_log(row) for row in rows]


def add_query_feedback(db_path: Path, log_id: str, helpful: bool, comment: str | None = None) -> bool:
    with connect(db_path) as connection:
        cursor = connection.execute(
            "UPDATE query_logs SET feedback = ?, feedback_comment = ? WHERE id = ?",
            ("up" if helpful else "down", (comment or "").strip()[:500] or None, log_id),
        )
        return cursor.rowcount > 0


def _percentile(ordered: list[float], ratio: float) -> float:
    if not ordered:
        return 0.0
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * ratio
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def query_stats(db_path: Path) -> dict:
    """Aggregate all recorded RAG/Agent requests for the lightweight ops view."""
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT kind, mode, status, latency_ms, input_tokens, output_tokens, cost, "
            "citations_count, warning, feedback FROM query_logs"
        ).fetchall()

    total = len(rows)
    latencies = sorted(float(row["latency_ms"] or 0.0) for row in rows)
    by_kind: dict[str, int] = {}
    by_mode: dict[str, int] = {}
    by_status: dict[str, int] = {}
    feedback = {"up": 0, "down": 0}
    warning_count = 0
    input_tokens = output_tokens = citations_total = 0
    cost_total = 0.0
    for row in rows:
        by_kind[row["kind"]] = by_kind.get(row["kind"], 0) + 1
        by_mode[row["mode"] or "unknown"] = by_mode.get(row["mode"] or "unknown", 0) + 1
        by_status[row["status"] or "unknown"] = by_status.get(row["status"] or "unknown", 0) + 1
        if row["feedback"] in feedback:
            feedback[row["feedback"]] += 1
        if row["warning"]:
            warning_count += 1
        input_tokens += int(row["input_tokens"] or 0)
        output_tokens += int(row["output_tokens"] or 0)
        cost_total += float(row["cost"] or 0.0)
        citations_total += int(row["citations_count"] or 0)

    fb_total = feedback["up"] + feedback["down"]
    return {
        "total_requests": total,
        "by_kind": by_kind,
        "by_mode": by_mode,
        "by_status": by_status,
        "latency_ms": {
            "avg": round(sum(latencies) / total, 1) if total else 0.0,
            "p50": round(_percentile(latencies, 0.50), 1),
            "p95": round(_percentile(latencies, 0.95), 1),
            "max": round(latencies[-1], 1) if latencies else 0.0,
        },
        "tokens": {"input": input_tokens, "output": output_tokens},
        "estimated_cost": round(cost_total, 6),
        "citations_total": citations_total,
        "warning_count": warning_count,
        "feedback": {
            "up": feedback["up"],
            "down": feedback["down"],
            "positive_rate": round(feedback["up"] / fb_total, 3) if fb_total else None,
        },
    }


def usage_since(db_path: Path, since_iso: str) -> dict:
    """Aggregate request count/tokens/cost since an ISO timestamp (for daily budgets)."""
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT COUNT(*) AS requests, "
            "COALESCE(SUM(input_tokens), 0) AS input_tokens, "
            "COALESCE(SUM(output_tokens), 0) AS output_tokens, "
            "COALESCE(SUM(cost), 0) AS cost "
            "FROM query_logs WHERE ts >= ?",
            (since_iso,),
        ).fetchone()
    return {
        "requests": int(row["requests"] or 0),
        "input_tokens": int(row["input_tokens"] or 0),
        "output_tokens": int(row["output_tokens"] or 0),
        "cost": round(float(row["cost"] or 0.0), 6),
    }


# --------------------------------------------------------------------------
# v0.5 identity: users + hashed session tokens
# --------------------------------------------------------------------------

def count_users(db_path: Path) -> int:
    with connect(db_path) as connection:
        return int(connection.execute("SELECT COUNT(*) FROM users").fetchone()[0])


def create_user(
    db_path: Path,
    *,
    username: str,
    password_hash: str,
    display_name: str = "",
    role: str = "member",
    department: str = "general",
    clearance: str = "internal",
    active: bool = True,
) -> dict:
    username = str(username or "").strip().lower()
    if not username:
        raise ValueError("用户名不能为空")
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO users (username, password_hash, display_name, role, department, clearance, active, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                username,
                password_hash,
                display_name or username,
                role,
                department,
                clearance,
                1 if active else 0,
                _iso(_now()),
            ),
        )
    return get_user(db_path, username)


def get_user(db_path: Path, username: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM users WHERE username = ?", (str(username or "").strip().lower(),)
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    item["active"] = bool(item.get("active"))
    return item


def insert_session(db_path: Path, token_hash: str, username: str, expires_at: str) -> None:
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO sessions (token_hash, username, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token_hash, username, _iso(_now()), expires_at),
        )


def get_session(db_path: Path, token_hash: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM sessions WHERE token_hash = ?", (token_hash,)
        ).fetchone()
    return dict(row) if row else None


def delete_session(db_path: Path, token_hash: str) -> None:
    with connect(db_path) as connection:
        connection.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))


# --------------------------------------------------------------------------
# v0.5 multi-turn agent threads (durable conversation state per thread)
# --------------------------------------------------------------------------

def get_thread(db_path: Path, thread_id: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM agent_threads WHERE thread_id = ?", (str(thread_id or ""),)
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    item["messages"] = json.loads(item.pop("messages_json") or "[]")
    item["citations"] = json.loads(item.pop("citations_json") or "[]")
    item["evidence"] = json.loads(item.pop("evidence_json", None) or "[]") if "evidence_json" in item else []
    return item


def save_thread(
    db_path: Path,
    *,
    thread_id: str,
    actor: str,
    messages: list[dict],
    citations: list[dict],
    pending_id: str | None = None,
    status: str | None = None,
    evidence: list[dict] | None = None,
) -> None:
    now = _iso(_now())
    messages_json = json.dumps(messages, ensure_ascii=False)
    citations_json = json.dumps(citations, ensure_ascii=False)
    evidence_json = json.dumps(evidence or [], ensure_ascii=False)
    with connect(db_path) as connection:
        existing = connection.execute(
            "SELECT created_at FROM agent_threads WHERE thread_id = ?", (thread_id,)
        ).fetchone()
        if existing:
            connection.execute(
                "UPDATE agent_threads SET actor = ?, messages_json = ?, citations_json = ?, "
                "evidence_json = ?, pending_id = ?, status = ?, updated_at = ? WHERE thread_id = ?",
                (actor, messages_json, citations_json, evidence_json, pending_id, status, now, thread_id),
            )
        else:
            connection.execute(
                "INSERT INTO agent_threads "
                "(thread_id, actor, messages_json, citations_json, evidence_json, pending_id, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (thread_id, actor, messages_json, citations_json, evidence_json, pending_id, status, now, now),
            )


# --------------------------------------------------------------------------
# v0.6 contract review: contracts, clauses, reviews, findings + reviewer decisions
# --------------------------------------------------------------------------

def insert_contract(db_path: Path, contract: dict, clauses: list[dict]) -> None:
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO contracts (id, filename, contract_type, stance, department, classification, "
            "uploaded_by, sha256, size_bytes, page_count, clause_count, parse_mode, full_text, "
            "previous_contract_id, tracked_changes, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                contract["id"],
                contract["filename"],
                contract.get("contract_type") or "purchase_service",
                contract.get("stance") or "party_a",
                contract.get("department") or "general",
                contract.get("classification") or "internal",
                contract.get("uploaded_by") or "system",
                contract["sha256"],
                int(contract.get("size_bytes") or 0),
                int(contract.get("page_count") or 1),
                int(contract.get("clause_count") or len(clauses)),
                contract.get("parse_mode") or "clause",
                contract["full_text"],
                contract.get("previous_contract_id"),
                int(contract.get("tracked_changes") or 0),
                contract["created_at"],
            ),
        )
        if clauses:
            connection.executemany(
                "INSERT INTO contract_clauses (contract_id, clause_id, idx, heading, content, page, char_start, char_end) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        contract["id"],
                        clause["clause_id"],
                        int(clause["idx"]),
                        clause.get("heading") or "",
                        clause["content"],
                        clause.get("page"),
                        int(clause.get("char_start") or 0),
                        int(clause.get("char_end") or 0),
                    )
                    for clause in clauses
                ],
            )


def get_contract(db_path: Path, contract_id: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM contracts WHERE id = ?", (str(contract_id or ""),)
        ).fetchone()
    return dict(row) if row else None


def list_contracts(
    db_path: Path,
    *,
    departments: list[str] | None = None,
    classifications: list[str] | None = None,
) -> list[dict]:
    clauses: list[str] = []
    params: list = []
    if departments is not None:
        if not departments:
            return []
        clauses.append(f"department IN ({', '.join('?' for _ in departments)})")
        params.extend(departments)
    if classifications is not None:
        if not classifications:
            return []
        clauses.append(f"classification IN ({', '.join('?' for _ in classifications)})")
        params.extend(classifications)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT id, filename, contract_type, stance, department, classification, uploaded_by, "
            "sha256, size_bytes, page_count, clause_count, parse_mode, previous_contract_id, "
            "tracked_changes, created_at "
            f"FROM contracts {where}ORDER BY created_at DESC, id DESC",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def delete_contract(db_path: Path, contract_id: str) -> bool:
    with connect(db_path) as connection:
        connection.execute("DELETE FROM contract_findings WHERE contract_id = ?", (contract_id,))
        connection.execute("DELETE FROM contract_reviews WHERE contract_id = ?", (contract_id,))
        connection.execute("DELETE FROM contract_clauses WHERE contract_id = ?", (contract_id,))
        connection.execute("DELETE FROM contract_review_jobs WHERE contract_id = ?", (contract_id,))
        cursor = connection.execute("DELETE FROM contracts WHERE id = ?", (contract_id,))
        return cursor.rowcount > 0


def get_contract_clauses(db_path: Path, contract_id: str) -> list[dict]:
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT * FROM contract_clauses WHERE contract_id = ? ORDER BY idx",
            (contract_id,),
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["idx"] = int(item.get("idx") or 0)
        items.append(item)
    return items


def insert_contract_review(db_path: Path, review: dict) -> None:
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO contract_reviews (id, contract_id, playbook_version, prompt_version, mode, status, "
            "summary, model, latency_ms, input_tokens, output_tokens, cost, currency, warning, "
            "dropped_unverified, dropped_invalid, dropped_validator, pii_redacted, validator_applied, "
            "cache_key, log_id, created_by, created_at, meta_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                review["id"],
                review["contract_id"],
                review["playbook_version"],
                review.get("prompt_version"),
                review["mode"],
                review["status"],
                review.get("summary") or "",
                review.get("model"),
                float(review.get("latency_ms") or 0.0),
                int(review.get("input_tokens") or 0),
                int(review.get("output_tokens") or 0),
                float(review.get("cost") or 0.0),
                review.get("currency") or "CNY",
                review.get("warning"),
                int(review.get("dropped_unverified") or 0),
                int(review.get("dropped_invalid") or 0),
                int(review.get("dropped_validator") or 0),
                int(review.get("pii_redacted") or 0),
                int(review.get("validator_applied") or 0),
                review.get("cache_key"),
                review.get("log_id"),
                review.get("created_by") or "system",
                review["created_at"],
                json.dumps(review.get("meta") or {}, ensure_ascii=False),
            ),
        )


def _decode_contract_review(row: sqlite3.Row) -> dict:
    item = dict(row)
    meta_json = item.pop("meta_json", None)
    try:
        item["meta"] = json.loads(meta_json) if meta_json else {}
    except ValueError:
        item["meta"] = {}
    return item


def get_latest_contract_review(db_path: Path, contract_id: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM contract_reviews WHERE contract_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (contract_id,),
        ).fetchone()
    return _decode_contract_review(row) if row else None


def list_contract_reviews(db_path: Path, contract_id: str, limit: int = 20) -> list[dict]:
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT * FROM contract_reviews WHERE contract_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (contract_id, max(1, int(limit))),
        ).fetchall()
    return [_decode_contract_review(row) for row in rows]


def insert_contract_findings(db_path: Path, findings: list[dict]) -> None:
    if not findings:
        return
    with connect(db_path) as connection:
        connection.executemany(
            "INSERT INTO contract_findings (review_id, contract_id, rule_id, rule_title, severity, "
            "category, clause_id, heading, quote, issue, suggestion, action, replacement_text, "
            "negotiation_tier, confidence, source, decision, meta_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    item["review_id"],
                    item["contract_id"],
                    item["rule_id"],
                    item.get("rule_title") or "",
                    item.get("severity") or "medium",
                    item.get("category") or "semantic",
                    item.get("clause_id"),
                    item.get("heading"),
                    item.get("quote") or "",
                    item.get("issue") or "",
                    item.get("suggestion") or "",
                    item.get("action") or "comment",
                    item.get("replacement_text") or "",
                    item.get("negotiation_tier") or "tradeable",
                    float(item.get("confidence") or 0.5),
                    item.get("source") or "llm",
                    item.get("decision") or "pending",
                    json.dumps(item.get("meta") or {}, ensure_ascii=False),
                )
                for item in findings
            ],
        )


def _decode_contract_finding(row: sqlite3.Row) -> dict:
    item = dict(row)
    meta_json = item.pop("meta_json", None)
    try:
        item["meta"] = json.loads(meta_json) if meta_json else {}
    except ValueError:
        item["meta"] = {}
    item["id"] = int(item["id"])
    item["confidence"] = float(item.get("confidence") or 0.0)
    return item


def list_contract_findings(db_path: Path, review_id: str) -> list[dict]:
    severity_order = {"high": 0, "medium": 1, "low": 2}
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT * FROM contract_findings WHERE review_id = ? ORDER BY id", (review_id,)
        ).fetchall()
    items = [_decode_contract_finding(row) for row in rows]
    items.sort(key=lambda item: (severity_order.get(item.get("severity"), 9), item["id"]))
    return items


def get_contract_finding(db_path: Path, contract_id: str, finding_id: int) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM contract_findings WHERE contract_id = ? AND id = ?",
            (contract_id, int(finding_id)),
        ).fetchone()
    return _decode_contract_finding(row) if row else None


def set_finding_decision(
    db_path: Path,
    contract_id: str,
    finding_id: int,
    *,
    decision: str,
    note: str | None,
    actor: str,
) -> bool:
    if decision not in {"pending", "accepted", "rejected"}:
        raise ValueError("decision 只能是 pending / accepted / rejected")
    with connect(db_path) as connection:
        cursor = connection.execute(
            "UPDATE contract_findings SET decision = ?, decision_note = ?, decided_by = ?, decided_at = ? "
            "WHERE contract_id = ? AND id = ?",
            (
                decision,
                (note or "").strip()[:500] or None,
                (actor or "system")[:60],
                _iso(_now()) if decision != "pending" else None,
                contract_id,
                int(finding_id),
            ),
        )
        return cursor.rowcount > 0


# --------------------------------------------------------------------------
# v1.0 contract review helpers: cache, async jobs, analytics
# --------------------------------------------------------------------------

def find_contract_review_by_cache_key(db_path: Path, cache_key: str) -> dict | None:
    if not cache_key:
        return None
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM contract_reviews WHERE cache_key = ? AND status IN ('completed', 'partial') "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (cache_key,),
        ).fetchone()
    return _decode_contract_review(row) if row else None


def create_contract_job(
    db_path: Path, job_id: str, contract_id: str, *, actor: str, force: bool
) -> dict:
    now = _iso(_now())
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO contract_review_jobs (id, contract_id, actor, status, stage, progress, message, force, created_at, updated_at) "
            "VALUES (?, ?, ?, 'queued', 'queued', 0, '排队中', ?, ?, ?)",
            (job_id, contract_id, (actor or "system")[:60], 1 if force else 0, now, now),
        )
    return get_contract_job(db_path, job_id) or {}


def update_contract_job(
    db_path: Path,
    job_id: str,
    *,
    status: str | None = None,
    stage: str | None = None,
    progress: int | None = None,
    message: str | None = None,
    review_id: str | None = None,
    error: str | None = None,
) -> None:
    assignments: list[str] = ["updated_at = ?"]
    params: list = [_iso(_now())]
    for column, value in (
        ("status", status),
        ("stage", stage),
        ("progress", None if progress is None else max(0, min(100, int(progress)))),
        ("message", message if message is None else str(message)[:300]),
        ("review_id", review_id),
        ("error", error if error is None else str(error)[:500]),
    ):
        if value is not None:
            assignments.append(f"{column} = ?")
            params.append(value)
    params.append(job_id)
    with connect(db_path) as connection:
        connection.execute(
            f"UPDATE contract_review_jobs SET {', '.join(assignments)} WHERE id = ?", params
        )


def get_contract_job(db_path: Path, job_id: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM contract_review_jobs WHERE id = ?", (str(job_id or ""),)
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    item["force"] = bool(item.get("force"))
    return item


def contract_review_analytics(db_path: Path) -> dict:
    """Aggregate human decisions per rule / source and review run stats."""
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT rule_id, rule_title, source, severity, decision, COUNT(*) AS n "
            "FROM contract_findings GROUP BY rule_id, rule_title, source, severity, decision"
        ).fetchall()
        review_row = connection.execute(
            "SELECT COUNT(*) AS reviews, COALESCE(SUM(input_tokens), 0) AS input_tokens, "
            "COALESCE(SUM(output_tokens), 0) AS output_tokens, "
            "COALESCE(AVG(latency_ms), 0) AS avg_latency_ms, COALESCE(SUM(cost), 0) AS cost, "
            "COALESCE(SUM(dropped_unverified), 0) AS dropped_unverified, "
            "COALESCE(SUM(dropped_validator), 0) AS dropped_validator, "
            "COALESCE(SUM(pii_redacted), 0) AS pii_redacted "
            "FROM contract_reviews"
        ).fetchone()
        contracts_row = connection.execute("SELECT COUNT(*) AS contracts FROM contracts").fetchone()

    by_rule: dict[str, dict] = {}
    by_source: dict[str, dict] = {}
    totals = {"total": 0, "pending": 0, "accepted": 0, "rejected": 0}

    def bucket(container: dict, key: str, label: str | None = None) -> dict:
        if key not in container:
            container[key] = {
                "key": key,
                "title": label or key,
                "total": 0,
                "pending": 0,
                "accepted": 0,
                "rejected": 0,
            }
        return container[key]

    for row in rows:
        n = int(row["n"])
        decision = row["decision"] if row["decision"] in {"pending", "accepted", "rejected"} else "pending"
        totals["total"] += n
        totals[decision] += n
        for container, key, label in (
            (by_rule, row["rule_id"], row["rule_title"]),
            (by_source, row["source"], row["source"]),
        ):
            item = bucket(container, key, label)
            item["total"] += n
            item[decision] += n
    for container in (by_rule, by_source):
        for item in container.values():
            decided = item["accepted"] + item["rejected"]
            item["decided"] = decided
            item["acceptance_rate"] = round(item["accepted"] / decided, 3) if decided else None
            item["reject_rate"] = round(item["rejected"] / decided, 3) if decided else None

    decided_total = totals["accepted"] + totals["rejected"]
    totals["decided"] = decided_total
    totals["acceptance_rate"] = round(totals["accepted"] / decided_total, 3) if decided_total else None
    totals["reject_rate"] = round(totals["rejected"] / decided_total, 3) if decided_total else None
    return {
        "totals": totals,
        "by_rule": sorted(by_rule.values(), key=lambda x: (-x["total"], x["key"])),
        "by_source": sorted(by_source.values(), key=lambda x: (-x["total"], x["key"])),
        "reviews": dict(review_row) if review_row else {},
        "contracts_count": int(contracts_row["contracts"]) if contracts_row else 0,
    }


# --------------------------------------------------------------------------
# v1.1 incident copilot runs
# --------------------------------------------------------------------------

def insert_incident_run(db_path: Path, run: dict) -> None:
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO incident_runs (id, thread_id, actor, question, service, scenario, status, severity, summary, "
            "diagnosis_json, evidence_json, tool_trace_json, citations_json, model, input_tokens, output_tokens, "
            "steps, tool_calls_used, latency_ms, prompt_version, warning, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run["id"],
                run.get("thread_id"),
                run.get("actor") or "system",
                run.get("question") or "",
                run.get("service"),
                run.get("scenario"),
                run.get("status") or "unknown",
                run.get("severity"),
                run.get("summary") or "",
                json.dumps(run.get("diagnosis") or {}, ensure_ascii=False),
                json.dumps(run.get("evidence") or [], ensure_ascii=False),
                json.dumps(run.get("tool_trace") or [], ensure_ascii=False),
                json.dumps(run.get("citations") or [], ensure_ascii=False),
                run.get("model"),
                int(run.get("input_tokens") or 0),
                int(run.get("output_tokens") or 0),
                int(run.get("steps") or 0),
                int(run.get("tool_calls_used") or 0),
                float(run.get("latency_ms") or 0.0),
                run.get("prompt_version"),
                run.get("warning"),
                run.get("created_at") or _iso(_now()),
            ),
        )


def _decode_incident_run(row: sqlite3.Row) -> dict:
    item = dict(row)
    for key, fallback in (
        ("diagnosis_json", "{}"),
        ("evidence_json", "[]"),
        ("tool_trace_json", "[]"),
        ("citations_json", "[]"),
    ):
        raw = item.pop(key, None)
        try:
            parsed = json.loads(raw) if raw else json.loads(fallback)
        except ValueError:
            parsed = json.loads(fallback)
        item[key.replace("_json", "")] = parsed
    return item


def get_incident_run(db_path: Path, run_id: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM incident_runs WHERE id = ?", (str(run_id or ""),)
        ).fetchone()
    return _decode_incident_run(row) if row else None


def list_incident_runs(
    db_path: Path, *, limit: int = 20, actor: str | None = None
) -> list[dict]:
    clauses: list[str] = []
    params: list = []
    if actor:
        clauses.append("actor = ?")
        params.append(actor)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    params.append(max(1, min(int(limit or 20), 200)))
    with connect(db_path) as connection:
        rows = connection.execute(
            f"SELECT * FROM incident_runs {where}ORDER BY created_at DESC, id DESC LIMIT ?",
            params,
        ).fetchall()
    return [_decode_incident_run(row) for row in rows]


def get_latest_incident_run_for_thread(db_path: Path, thread_id: str) -> dict | None:
    if not thread_id:
        return None
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM incident_runs WHERE thread_id = ? ORDER BY created_at DESC, id DESC LIMIT 1",
            (str(thread_id),),
        ).fetchone()
    return _decode_incident_run(row) if row else None


# ---------------------------------------------------------------------------
# v1.2 workflow automation: runs, per-node steps, append-only events
# ---------------------------------------------------------------------------

_WORKFLOW_RUN_COLUMNS = ("status", "context_json", "current_node", "waiting_node", "error", "finished_at", "title")
_WORKFLOW_STEP_COLUMNS = (
    "status", "attempts", "output_json", "error", "idempotency_key", "approval_json",
    "started_at", "finished_at", "duration_ms",
)


def _decode_workflow_run(row: sqlite3.Row) -> dict:
    item = dict(row)
    try:
        item["inputs"] = json.loads(item.pop("input_json") or "{}")
    except (TypeError, ValueError):
        item["inputs"] = {}
    try:
        item["context"] = json.loads(item.pop("context_json") or "{}")
    except (TypeError, ValueError):
        item["context"] = {}
    return item


def create_workflow_run(db_path: Path, run: dict) -> dict:
    now = _iso(_now())
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO workflow_runs (id, workflow_id, workflow_version, definition_hash, title, status, "
            "input_json, context_json, created_by, idempotency_key, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, '{}', ?, ?, ?, ?)",
            (
                run["id"],
                run["workflow_id"],
                run.get("workflow_version") or "",
                run.get("definition_hash") or "",
                (run.get("title") or "")[:160],
                run.get("status") or "queued",
                json.dumps(run.get("inputs") or {}, ensure_ascii=False),
                (run.get("created_by") or "system")[:60],
                run.get("idempotency_key"),
                now,
                now,
            ),
        )
    return get_workflow_run(db_path, run["id"]) or {}


def update_workflow_run(db_path: Path, run_id: str, **fields) -> None:
    assignments: list[str] = ["updated_at = ?"]
    params: list = [_iso(_now())]
    for key in _WORKFLOW_RUN_COLUMNS:
        if key not in fields or fields[key] is None:
            continue
        value = fields[key]
        if key == "context_json" and not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False, default=str)
        assignments.append(f"{key} = ?")
        params.append(value)
    params.append(run_id)
    with connect(db_path) as connection:
        connection.execute(f"UPDATE workflow_runs SET {', '.join(assignments)} WHERE id = ?", params)


def get_workflow_run(db_path: Path, run_id: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM workflow_runs WHERE id = ?", (str(run_id or ""),)
        ).fetchone()
    return _decode_workflow_run(row) if row else None


def get_workflow_run_by_idempotency(db_path: Path, key: str) -> dict | None:
    if not key:
        return None
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM workflow_runs WHERE idempotency_key = ?", (str(key),)
        ).fetchone()
    return _decode_workflow_run(row) if row else None


def list_workflow_runs(
    db_path: Path,
    *,
    limit: int = 20,
    workflow_id: str | None = None,
    created_by: str | None = None,
    status: str | None = None,
) -> list[dict]:
    clauses: list[str] = []
    params: list = []
    if workflow_id:
        clauses.append("workflow_id = ?")
        params.append(workflow_id)
    if created_by:
        clauses.append("created_by = ?")
        params.append(created_by)
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    params.append(max(1, min(int(limit or 20), 200)))
    with connect(db_path) as connection:
        rows = connection.execute(
            f"SELECT * FROM workflow_runs {where}ORDER BY created_at DESC, id DESC LIMIT ?", params
        ).fetchall()
    return [_decode_workflow_run(row) for row in rows]


def create_workflow_step(
    db_path: Path,
    run_id: str,
    node_id: str,
    node_type: str,
    title: str,
    seq: int,
    input_payload: dict | None = None,
) -> None:
    with connect(db_path) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO workflow_steps (run_id, node_id, node_type, title, seq, status, input_json) "
            "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
            (run_id, node_id, node_type, title or node_id, int(seq), json.dumps(input_payload or {}, ensure_ascii=False)),
        )


def _decode_workflow_step(row: sqlite3.Row) -> dict:
    item = dict(row)
    for column, target, fallback in (
        ("input_json", "input", {}),
        ("output_json", "output", None),
        ("approval_json", "approval", None),
    ):
        raw = item.pop(column, None)
        try:
            item[target] = json.loads(raw) if raw else fallback
        except (TypeError, ValueError):
            item[target] = fallback
    return item


def update_workflow_step(db_path: Path, run_id: str, node_id: str, **fields) -> None:
    assignments: list[str] = []
    params: list = []
    for key in _WORKFLOW_STEP_COLUMNS:
        if key not in fields:
            continue
        value = fields[key]
        if key in {"output_json", "approval_json"}:
            if value is None:
                continue
            if not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False, default=str)
        assignments.append(f"{key} = ?")
        params.append(value)
    if not assignments:
        return
    params.extend([run_id, node_id])
    with connect(db_path) as connection:
        connection.execute(
            f"UPDATE workflow_steps SET {', '.join(assignments)} WHERE run_id = ? AND node_id = ?", params
        )


def get_workflow_step(db_path: Path, run_id: str, node_id: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM workflow_steps WHERE run_id = ? AND node_id = ?", (run_id, node_id)
        ).fetchone()
    return _decode_workflow_step(row) if row else None


def list_workflow_steps(db_path: Path, run_id: str) -> list[dict]:
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT * FROM workflow_steps WHERE run_id = ? ORDER BY seq ASC, id ASC", (run_id,)
        ).fetchall()
    return [_decode_workflow_step(row) for row in rows]


def add_workflow_event(
    db_path: Path, run_id: str, event_type: str, node_id: str | None = None, payload: dict | None = None
) -> None:
    with connect(db_path) as connection:
        connection.execute(
            "INSERT INTO workflow_events (run_id, ts, type, node_id, payload_json) VALUES (?, ?, ?, ?, ?)",
            (
                run_id,
                _iso(_now()),
                event_type,
                node_id,
                json.dumps(payload or {}, ensure_ascii=False, default=str),
            ),
        )


def list_workflow_events(db_path: Path, run_id: str, limit: int = 200) -> list[dict]:
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT * FROM workflow_events WHERE run_id = ? ORDER BY id ASC LIMIT ?",
            (run_id, max(1, min(int(limit or 200), 1000))),
        ).fetchall()
    events = []
    for row in rows:
        item = dict(row)
        try:
            item["payload"] = json.loads(item.pop("payload_json") or "{}")
        except (TypeError, ValueError):
            item["payload"] = {}
        events.append(item)
    return events


# ---------------------------------------------------------------------------
# v1.3 P0-1: durable background job queue (SQLite, claim via BEGIN IMMEDIATE)
# ---------------------------------------------------------------------------

_JOB_COLUMNS = (
    "kind", "payload_json", "status", "attempts", "max_attempts", "run_after",
    "lease_until", "lease_owner", "idempotency_key", "result_json", "last_error",
    "created_at", "updated_at", "finished_at",
)


def _decode_job(row: sqlite3.Row) -> dict:
    item = dict(row)
    for column, target, fallback in (
        ("payload_json", "payload", {}),
        ("result_json", "result", None),
    ):
        raw = item.pop(column, None)
        try:
            item[target] = json.loads(raw) if raw else fallback
        except (TypeError, ValueError):
            item[target] = fallback
    return item


def enqueue_job(
    db_path: Path,
    kind: str,
    payload: dict | None = None,
    *,
    max_attempts: int = 3,
    run_after: str | None = None,
    idempotency_key: str | None = None,
    job_id: str | None = None,
    now_iso: str | None = None,
) -> dict:
    """Insert a job; an existing ``idempotency_key`` returns the original job."""
    kind = str(kind or "").strip()
    if not kind:
        raise ValueError("job kind 不能为空")
    now = now_iso or _iso(_now())
    key = (idempotency_key or "").strip() or None
    if key:
        existing = get_job_by_idempotency(db_path, key)
        if existing:
            return existing
    job_id = job_id or ("job_" + uuid.uuid4().hex[:12])
    with connect(db_path) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO jobs (id, kind, payload_json, status, attempts, max_attempts, "
            "run_after, idempotency_key, created_at, updated_at) VALUES (?, ?, ?, 'queued', 0, ?, ?, ?, ?, ?)",
            (
                job_id,
                kind,
                json.dumps(payload or {}, ensure_ascii=False, default=str),
                max(1, int(max_attempts)),
                run_after or now,
                key,
                now,
                now,
            ),
        )
    if key:
        return get_job_by_idempotency(db_path, key) or get_job(db_path, job_id) or {}
    return get_job(db_path, job_id) or {}


def get_job(db_path: Path, job_id: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute("SELECT * FROM jobs WHERE id = ?", (str(job_id or ""),)).fetchone()
    return _decode_job(row) if row else None


def get_job_by_idempotency(db_path: Path, key: str) -> dict | None:
    if not key:
        return None
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM jobs WHERE idempotency_key = ?", (str(key),)
        ).fetchone()
    return _decode_job(row) if row else None


def list_jobs(
    db_path: Path,
    *,
    status: str | None = None,
    kind: str | None = None,
    limit: int = 50,
) -> list[dict]:
    clauses: list[str] = []
    params: list = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    params.append(max(1, min(int(limit or 50), 500)))
    with connect(db_path) as connection:
        rows = connection.execute(
            f"SELECT * FROM jobs {where}ORDER BY created_at DESC, id DESC LIMIT ?", params
        ).fetchall()
    return [_decode_job(row) for row in rows]


def count_jobs(db_path: Path, *, status: str | None = None, kind: str | None = None) -> dict:
    clauses: list[str] = []
    params: list = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    with connect(db_path) as connection:
        rows = connection.execute(
            f"SELECT status, COUNT(*) AS n FROM jobs {where}GROUP BY status", params
        ).fetchall()
    counts = {row["status"]: int(row["n"]) for row in rows}
    counts["total"] = sum(counts.values())
    return counts


def has_pending_jobs(db_path: Path) -> bool:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT 1 FROM jobs WHERE status IN ('queued', 'running') LIMIT 1"
        ).fetchone()
    return row is not None


def claim_job(
    db_path: Path,
    worker_id: str,
    *,
    lease_seconds: int = 60,
    kinds: list[str] | None = None,
    now_iso: str | None = None,
) -> dict | None:
    """Atomically claim one runnable job (queued & due, or lease expired).

    Uses ``BEGIN IMMEDIATE`` so only one worker wins a given row even when
    several worker processes/threads poll the same SQLite database.
    """
    import time as _time

    now_dt = _now()
    now = now_iso or _iso(now_dt)
    lease_until = _iso(
        datetime.fromisoformat(now.replace("Z", "+00:00")) + timedelta(seconds=max(1, int(lease_seconds)))
    ) if now_iso else _iso(now_dt + timedelta(seconds=max(1, int(lease_seconds))))
    kind_clause = ""
    kind_params: list = []
    if kinds:
        kind_clause = f" AND kind IN ({', '.join('?' for _ in kinds)})"
        kind_params = list(kinds)
    last_error: Exception | None = None
    for attempt in range(8):
        connection = None
        try:
            connection = sqlite3.connect(str(db_path), timeout=15, isolation_level=None)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 15000")
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM jobs WHERE ("
                " (status = 'queued' AND run_after <= ?)"
                " OR (status = 'running' AND (lease_until IS NULL OR lease_until < ?))"
                f"){kind_clause} ORDER BY run_after ASC, created_at ASC LIMIT 1",
                [now, now, *kind_params],
            ).fetchone()
            if row is None:
                connection.execute("COMMIT")
                return None
            connection.execute(
                "UPDATE jobs SET status = 'running', attempts = attempts + 1, lease_owner = ?, "
                "lease_until = ?, updated_at = ? WHERE id = ?",
                (worker_id, lease_until, now, row["id"]),
            )
            connection.execute("COMMIT")
            job = _decode_job(row)
            job.update(
                {
                    "status": "running",
                    "attempts": int(row["attempts"]) + 1,
                    "lease_owner": worker_id,
                    "lease_until": lease_until,
                }
            )
            return job
        except sqlite3.OperationalError as exc:
            last_error = exc
            if connection is not None:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                _time.sleep(0.05 * (attempt + 1))
                continue
            raise
        finally:
            if connection is not None:
                connection.close()
    if last_error is not None:
        raise last_error
    return None


def heartbeat_job(db_path: Path, job_id: str, worker_id: str, *, lease_seconds: int = 60) -> bool:
    now_dt = _now()
    lease_until = _iso(now_dt + timedelta(seconds=max(1, int(lease_seconds))))
    with connect(db_path) as connection:
        cursor = connection.execute(
            "UPDATE jobs SET lease_until = ?, updated_at = ? "
            "WHERE id = ? AND status = 'running' AND lease_owner = ?",
            (lease_until, _iso(now_dt), str(job_id), str(worker_id)),
        )
        return cursor.rowcount > 0


def complete_job(db_path: Path, job_id: str, worker_id: str, result: dict | None = None) -> bool:
    now = _iso(_now())
    with connect(db_path) as connection:
        cursor = connection.execute(
            "UPDATE jobs SET status = 'succeeded', result_json = ?, last_error = NULL, "
            "lease_owner = NULL, lease_until = NULL, finished_at = ?, updated_at = ? "
            "WHERE id = ? AND status = 'running' AND lease_owner = ?",
            (json.dumps(result or {}, ensure_ascii=False, default=str), now, now, str(job_id), str(worker_id)),
        )
        return cursor.rowcount > 0


def fail_job(
    db_path: Path,
    job_id: str,
    worker_id: str,
    error: str,
    *,
    backoff_seconds: float = 5.0,
) -> dict | None:
    """Record a failed attempt: reschedule with backoff or mark failed terminally."""
    now_dt = _now()
    now = _iso(now_dt)
    with connect(db_path) as connection:
        row = connection.execute("SELECT * FROM jobs WHERE id = ?", (str(job_id),)).fetchone()
        if row is None or row["status"] != "running" or row["lease_owner"] != worker_id:
            return None
        attempts = int(row["attempts"] or 0)
        if attempts >= int(row["max_attempts"] or 1):
            connection.execute(
                "UPDATE jobs SET status = 'failed', last_error = ?, lease_owner = NULL, lease_until = NULL, "
                "finished_at = ?, updated_at = ? WHERE id = ?",
                (str(error)[:500], now, now, str(job_id)),
            )
        else:
            delay = max(0.0, float(backoff_seconds)) * attempts
            run_after = _iso(now_dt + timedelta(seconds=delay))
            connection.execute(
                "UPDATE jobs SET status = 'queued', last_error = ?, lease_owner = NULL, lease_until = NULL, "
                "run_after = ?, updated_at = ? WHERE id = ?",
                (str(error)[:500], run_after, now, str(job_id)),
            )
    return get_job(db_path, job_id)


def cancel_job(db_path: Path, job_id: str) -> bool:
    now = _iso(_now())
    with connect(db_path) as connection:
        cursor = connection.execute(
            "UPDATE jobs SET status = 'cancelled', lease_owner = NULL, lease_until = NULL, "
            "finished_at = ?, updated_at = ? WHERE id = ? AND status IN ('queued', 'running')",
            (now, now, str(job_id)),
        )
        return cursor.rowcount > 0


def recover_expired_jobs(db_path: Path, *, now_iso: str | None = None) -> int:
    """Requeue running jobs whose lease has expired (crashed workers)."""
    now = now_iso or _iso(_now())
    with connect(db_path) as connection:
        cursor = connection.execute(
            "UPDATE jobs SET status = 'queued', lease_owner = NULL, lease_until = NULL, "
            "run_after = ?, updated_at = ? "
            "WHERE status = 'running' AND (lease_until IS NULL OR lease_until < ?)",
            (now, now, now),
        )
        return int(cursor.rowcount or 0)


# ---------------------------------------------------------------------------
# v1.3 P0-2: workflow side-effect registry (durable idempotency for handlers)
# ---------------------------------------------------------------------------

def get_workflow_effect(db_path: Path, key: str) -> dict | None:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT * FROM workflow_effects WHERE key = ?", (str(key),)
        ).fetchone()
    if not row:
        return None
    item = dict(row)
    try:
        item["result"] = json.loads(item.pop("result_json") or "null")
    except (TypeError, ValueError):
        item["result"] = None
    return item


def record_workflow_effect(
    db_path: Path, key: str, run_id: str, node_id: str, kind: str, result: dict | None
) -> dict:
    payload = json.dumps(result if isinstance(result, dict) else {"value": result}, ensure_ascii=False, default=str)
    with connect(db_path) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO workflow_effects (key, run_id, node_id, kind, result_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (str(key), str(run_id), str(node_id), str(kind), payload, _iso(_now())),
        )
    return get_workflow_effect(db_path, key) or {}


def list_workflow_effects(db_path: Path, run_id: str) -> list[dict]:
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT * FROM workflow_effects WHERE run_id = ? ORDER BY created_at ASC, key ASC",
            (str(run_id),),
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        try:
            item["result"] = json.loads(item.pop("result_json") or "null")
        except (TypeError, ValueError):
            item["result"] = None
        items.append(item)
    return items


# ---------------------------------------------------------------------------
# v1.3 P0-4: account lifecycle helpers + retention pruning
# ---------------------------------------------------------------------------

def list_users(db_path: Path) -> list[dict]:
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT username, display_name, role, department, clearance, active, "
            "failed_attempts, locked_until, password_changed_at, created_at FROM users ORDER BY username"
        ).fetchall()
    items = []
    for row in rows:
        item = dict(row)
        item["active"] = bool(item.get("active"))
        items.append(item)
    return items


def update_user_password(db_path: Path, username: str, password_hash: str) -> None:
    now = _iso(_now())
    with connect(db_path) as connection:
        connection.execute(
            "UPDATE users SET password_hash = ?, failed_attempts = 0, locked_until = NULL, "
            "password_changed_at = ? WHERE username = ?",
            (password_hash, now, str(username or "").strip().lower()),
        )


def record_login_failure(
    db_path: Path, username: str, *, max_failures: int, lockout_seconds: int
) -> dict:
    username = str(username or "").strip().lower()
    now_dt = _now()
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT failed_attempts FROM users WHERE username = ?", (username,)
        ).fetchone()
        if row is None:
            return {"failed_attempts": 0, "locked_until": None}
        failures = int(row["failed_attempts"] or 0) + 1
        locked_until = None
        if failures >= max(1, int(max_failures)):
            locked_until = _iso(now_dt + timedelta(seconds=max(1, int(lockout_seconds))))
        connection.execute(
            "UPDATE users SET failed_attempts = ?, locked_until = COALESCE(?, locked_until) "
            "WHERE username = ?",
            (failures, locked_until, username),
        )
    return {"failed_attempts": failures, "locked_until": locked_until}


def clear_login_failures(db_path: Path, username: str) -> None:
    with connect(db_path) as connection:
        connection.execute(
            "UPDATE users SET failed_attempts = 0, locked_until = NULL WHERE username = ?",
            (str(username or "").strip().lower(),),
        )


def set_user_active(db_path: Path, username: str, active: bool) -> bool:
    with connect(db_path) as connection:
        cursor = connection.execute(
            "UPDATE users SET active = ? WHERE username = ?",
            (1 if active else 0, str(username or "").strip().lower()),
        )
        return cursor.rowcount > 0


def delete_user_sessions(db_path: Path, username: str, *, keep_token_hash: str | None = None) -> int:
    with connect(db_path) as connection:
        if keep_token_hash:
            cursor = connection.execute(
                "DELETE FROM sessions WHERE username = ? AND token_hash != ?",
                (str(username or "").strip().lower(), keep_token_hash),
            )
        else:
            cursor = connection.execute(
                "DELETE FROM sessions WHERE username = ?", (str(username or "").strip().lower(),)
            )
        return int(cursor.rowcount or 0)


def prune_old_records(
    db_path: Path,
    *,
    audit_retention_days: int = 180,
    query_log_retention_days: int = 90,
    now: datetime | None = None,
) -> dict:
    """Delete audit/query-log rows and expired sessions older than retention."""
    current = now or _now()
    audit_cutoff = _iso(current - timedelta(days=max(1, int(audit_retention_days))))
    query_cutoff = _iso(current - timedelta(days=max(1, int(query_log_retention_days))))
    now_iso = _iso(current)
    with connect(db_path) as connection:
        audit_deleted = connection.execute(
            "DELETE FROM audit_log WHERE ts < ?", (audit_cutoff,)
        ).rowcount
        query_deleted = connection.execute(
            "DELETE FROM query_logs WHERE ts < ?", (query_cutoff,)
        ).rowcount
        session_deleted = connection.execute(
            "DELETE FROM sessions WHERE expires_at < ?", (now_iso,)
        ).rowcount
    return {
        "audit_deleted": int(audit_deleted or 0),
        "query_logs_deleted": int(query_deleted or 0),
        "sessions_deleted": int(session_deleted or 0),
        "audit_cutoff": audit_cutoff,
        "query_log_cutoff": query_cutoff,
    }


def fetch_chunk_parents(db_path: Path, parent_ids: list[int]) -> dict[int, dict]:
    """Load parent chunks by id (v1.5 small-to-big retrieval)."""
    ids = [int(value) for value in parent_ids if value]
    if not ids:
        return {}
    placeholders = ", ".join("?" for _ in ids)
    with connect(db_path) as connection:
        rows = connection.execute(
            f"SELECT * FROM chunk_parents WHERE id IN ({placeholders})", ids
        ).fetchall()
    return {int(row["id"]): dict(row) for row in rows}


# ------------------------------------------------------- deploy events (v1.6)
_DEPLOY_FIELDS = (
    "event_id", "service", "version", "commit_sha", "environment", "actor",
    "status", "title", "detail", "rollback_plan", "source", "occurred_at",
)


def record_deploy_event(db_path: Path, event: dict) -> tuple[dict, bool]:
    """Insert one deploy event idempotently (deduped by event_id).

    Returns ``(stored_row, created)``; ``created`` is False when the event_id
    was already present (CI webhook retries stay harmless).
    """
    from datetime import datetime, timezone

    event_id = str(event.get("event_id") or "").strip()
    if not event_id:
        raise ValueError("event_id 不能为空")
    service = str(event.get("service") or "").strip()
    if not service:
        raise ValueError("service 不能为空")
    occurred_at = str(event.get("occurred_at") or "").strip() or datetime.now(timezone.utc).isoformat(timespec="seconds")
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    version = str(event.get("version") or "")
    environment = str(event.get("environment") or "")
    title = str(event.get("title") or "").strip()
    if not title:
        parts = ["部署"]
        if version:
            parts.append(version)
        if environment:
            parts.append(f"到 {environment}")
        title = " ".join(parts)
    values = {
        "event_id": event_id,
        "service": service,
        "version": version,
        "commit_sha": str(event.get("commit_sha") or ""),
        "environment": environment,
        "actor": str(event.get("actor") or ""),
        "status": str(event.get("status") or "success"),
        "title": title,
        "detail": str(event.get("detail") or ""),
        "rollback_plan": str(event.get("rollback_plan") or ""),
        "source": str(event.get("source") or ""),
        "occurred_at": occurred_at,
    }
    with connect(db_path) as connection:
        cursor = connection.execute(
            "INSERT OR IGNORE INTO deploy_events (event_id, service, version, commit_sha, environment, actor, "
            "status, title, detail, rollback_plan, source, occurred_at, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                values["event_id"], values["service"], values["version"], values["commit_sha"],
                values["environment"], values["actor"], values["status"], values["title"],
                values["detail"], values["rollback_plan"], values["source"], values["occurred_at"],
                created_at,
            ),
        )
        created = cursor.rowcount > 0
        row = connection.execute(
            "SELECT * FROM deploy_events WHERE event_id = ?", (event_id,)
        ).fetchone()
    return dict(row), created


def list_deploy_events(
    db_path: Path,
    service: str | None = None,
    *,
    since_iso: str | None = None,
    limit: int = 20,
) -> list[dict]:
    """List deploy events (newest first), optionally filtered by service / time."""
    clauses: list[str] = []
    params: list[object] = []
    if service:
        clauses.append("lower(service) = ?")
        params.append(service.strip().lower())
    if since_iso:
        clauses.append("occurred_at >= ?")
        params.append(since_iso)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params.append(max(1, min(int(limit), 200)))
    try:
        with connect(db_path) as connection:
            rows = connection.execute(
                f"SELECT * FROM deploy_events{where} ORDER BY occurred_at DESC, id DESC LIMIT ?", params
            ).fetchall()
    except sqlite3.OperationalError:
        # Table missing (DB created by an older version / not initialised yet):
        # behave like an empty event window instead of breaking incident tools.
        return []
    return [dict(row) for row in rows]
