"""FastAPI entrypoint for the enterprise knowledge assistant MVP (v0.5).

v0.5: local login + RBAC, document department/classification ACL enforced in
both Qdrant and BM25 retrieval, guardrails, rate limiting, daily budget guard,
multi-turn Agent threads with post-confirmation resume, and SSE streaming.
"""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import observability, security, store
from .agent_service import resume_after_confirmation, run_agent
from .config import Settings
from .embeddings import EmbeddingError, build_embedding_provider
from .index import ensure_index, index_status, make_vector_store
from .ingest import ingest_bytes
from .query_service import run_query, run_query_stream
from .rate_limit import RateLimiter
from .vector_store import VectorStoreError

STATIC_DIR = Path(__file__).resolve().parent / "static"
THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=60)
    password: str = Field(..., min_length=1, max_length=200)


class QueryRequest(BaseModel):
    question: str = Field(..., min_length=1, max_length=1000)
    top_k: int | None = Field(default=None, ge=1, le=10)
    actor: str | None = Field(default=None, max_length=60)


class FeedbackRequest(BaseModel):
    helpful: bool
    comment: str | None = Field(default=None, max_length=500)
    actor: str | None = Field(default=None, max_length=60)


class AgentChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    actor: str | None = Field(default=None, max_length=60)
    thread_id: str | None = Field(default=None, max_length=64)


class ConfirmRequest(BaseModel):
    confirmation_id: str = Field(..., min_length=3, max_length=80)
    approve: bool
    actor: str | None = Field(default=None, max_length=60)


CONFIRM_MESSAGES = {
    "approved": "已确认并创建工单。",
    "already_approved": "该确认单之前已执行过，返回已有结果（不会重复创建）。",
    "rejected": "已拒绝，本次不会创建工单。",
    "expired": "确认单已过期，未执行任何写操作；请重新发起。",
}


def _bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip() or None
    return None


def _normalize_thread_id(raw: str | None) -> str:
    value = (raw or "").strip()
    if not value:
        return uuid.uuid4().hex[:16]
    if not THREAD_ID_RE.match(value):
        raise HTTPException(status_code=422, detail="thread_id 只允许字母、数字、下划线和连字符（4–64 位）")
    return value


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    store.init_db(settings.db_path)
    store.seed_demo_tickets(settings.db_path)
    if settings.seed_demo_users:
        security.seed_demo_users(settings.db_path)
    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    index_info = ensure_index(settings, provider, vector_store)
    limiter = RateLimiter()

    app = FastAPI(
        title="企业知识库助手 MVP",
        description=(
            "RAG + LangGraph Agent MVP v0.5：本地登录/RBAC、文档部门与密级过滤、"
            "工具授权与人工确认、多轮会话、SSE 流式回答、请求日志/成本与评测门禁。"
        ),
        version="0.5.0",
    )
    app.state.settings = settings
    app.state.provider = provider
    app.state.vector_store = vector_store
    app.state.index_info = index_info
    app.state.limiter = limiter

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # ------------------------------------------------------------------ auth
    def current_user(authorization: str | None = Header(default=None)) -> dict:
        if not settings.auth_required:
            return {
                "username": None,
                "display_name": "匿名演示",
                "role": "admin",
                "department": None,
                "clearance": "confidential",
                "anonymous": True,
            }
        token = _bearer_token(authorization)
        user = security.resolve_session(settings.db_path, token) if token else None
        if not user:
            raise HTTPException(
                status_code=401,
                detail="未登录或会话已过期，请先登录",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return user

    def ops_user(user: dict = Depends(current_user)) -> dict:
        if not security.can_view_ops(user):
            raise HTTPException(status_code=403, detail="需要审批人或管理员角色")
        return user

    def approver_user(user: dict = Depends(current_user)) -> dict:
        if not security.can_confirm(user):
            raise HTTPException(status_code=403, detail="只有审批人或管理员可以确认写操作")
        return user

    def enforce_rate(request: Request, user: dict) -> None:
        limit = settings.rate_limit_per_minute
        if limit <= 0:
            return
        if user and not user.get("anonymous") and user.get("username"):
            key = f"user:{user['username']}"
        else:
            key = f"ip:{(request.client.host if request.client else 'unknown')}"
        allowed, retry_after = limiter.allow(key, limit)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="请求过于频繁，请稍后重试",
                headers={"Retry-After": str(max(1, int(retry_after) + 1))},
            )

    def actor_for(user: dict, fallback: str | None = None) -> str:
        if not security.is_anonymous(user):
            return str(user.get("username"))[:60]
        return (fallback or "demo-user").strip()[:60] or "demo-user"

    # ------------------------------------------------------------- auth APIs
    @app.post("/api/auth/login")
    def login(payload: LoginRequest, request: Request) -> dict:
        ip = request.client.host if request.client else "unknown"
        allowed, retry_after = limiter.allow(f"login:{ip}", 30)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="登录尝试过于频繁，请稍后重试",
                headers={"Retry-After": str(max(1, int(retry_after) + 1))},
            )
        if not settings.auth_required:
            user = {
                "username": None,
                "display_name": "匿名演示",
                "role": "admin",
                "department": None,
                "clearance": "confidential",
                "anonymous": True,
            }
            return {"token": "", "expires_at": None, "user": user}
        user = security.authenticate(settings.db_path, payload.username, payload.password)
        if not user:
            store.audit(
                settings.db_path,
                (payload.username or "unknown")[:60],
                "auth_login",
                {"username": (payload.username or "")[:60]},
                "failed",
            )
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        session = security.create_session(
            settings.db_path, user["username"], settings.session_ttl_seconds
        )
        store.audit(settings.db_path, user["username"], "auth_login", {"ip": ip}, "ok")
        return {
            "token": session["token"],
            "expires_at": session["expires_at"],
            "user": security.public_user(user),
        }

    @app.post("/api/auth/logout")
    def logout(
        authorization: str | None = Header(default=None),
        user: dict = Depends(current_user),
    ) -> dict:
        token = _bearer_token(authorization)
        security.revoke_session(settings.db_path, token or "")
        if not security.is_anonymous(user):
            store.audit(settings.db_path, user["username"], "auth_logout", {}, "ok")
        return {"ok": True}

    @app.get("/api/auth/me")
    def me(user: dict = Depends(current_user)) -> dict:
        return {"user": security.public_user(user), "anonymous": security.is_anonymous(user)}

    # ------------------------------------------------------------ static/health
    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        index_file = STATIC_DIR / "index.html"
        if not index_file.exists():
            raise HTTPException(status_code=404, detail="前端页面不存在")
        return FileResponse(index_file)

    @app.head("/", include_in_schema=False)
    def index_head() -> Response:
        return Response(status_code=200)

    @app.get("/api/health")
    def health() -> dict:
        status = index_status(settings, provider, vector_store)
        return {
            "status": "ok",
            "version": "0.5.0",
            "llm_configured": settings.llm_enabled,
            "llm_model": settings.llm_model if settings.llm_enabled else None,
            "prompt_version": observability.active_prompt_version(settings),
            "observability": {
                "query_logs": "sqlite",
                "feedback": "enabled",
                "cost_tracking": {
                    "currency": settings.cost_currency,
                    "priced": bool(
                        settings.llm_price_input_per_1m > 0 or settings.llm_price_output_per_1m > 0
                    ),
                },
            },
            "governance": {
                "auth_required": settings.auth_required,
                "auth_mode": "local_bearer_sessions" if settings.auth_required else "disabled_demo",
                "rbac_roles": list(security.ROLES),
                "classifications": list(security.CLASSIFICATIONS),
                "department_acl": "documents visible if department in ['general', own department] (admin: all)",
                "acl_enforced_on": ["qdrant_payload_filter", "bm25_corpus"],
                "rate_limit_per_minute": settings.rate_limit_per_minute,
                "daily_request_limit": settings.daily_request_limit,
                "daily_cost_limit": settings.daily_cost_limit,
                "guardrails": "heuristic_prompt_injection_screen + prompt_hardening",
                "demo_users": [item["username"] for item in security.DEMO_USERS]
                if settings.seed_demo_users and settings.auth_required
                else [],
            },
            "agent": {
                "framework": "langgraph",
                "llm_enabled": settings.llm_enabled,
                "tools": ["search_knowledge", "get_ticket", "create_ticket"],
                "write_requires_confirmation": True,
                "confirm_roles": ["approver", "admin"],
                "max_steps": settings.agent_max_steps,
                "max_tool_calls": settings.agent_max_tool_calls,
                "pending_ttl_seconds": settings.pending_ttl_seconds,
                "multi_turn_threads": True,
                "resume_after_confirmation": True,
            },
            "embedding": {
                "provider": provider.name,
                "model": provider.model,
                "dim": provider.dim,
                "signature": provider.signature,
                "is_semantic": provider.name != "local_hash",
            },
            "vector_store": status["qdrant"],
            "index": {
                "signature": status["embedding_signature"],
                "dim": status["embedding_dim"],
                "startup": index_info,
            },
            "retrieval": "hybrid_rrf(bm25 + qdrant cosine) + acl_filter + vector/BM25 thresholds",
            "streaming": "sse:/api/query/stream",
            "corpus": store.corpus_stats(settings.db_path),
            "chunk_size": settings.chunk_size,
            "chunk_overlap": settings.chunk_overlap,
        }

    # ------------------------------------------------------------- documents
    @app.get("/api/documents")
    def list_documents(user: dict = Depends(current_user)) -> dict:
        acl = security.user_acl(user)
        documents = store.list_documents(
            settings.db_path,
            departments=acl["departments"],
            classifications=acl["classifications"],
        )
        return {
            "documents": documents,
            "visibility": {
                "departments": acl["departments"],
                "classifications": acl["classifications"],
            },
        }

    @app.post("/api/documents")
    def upload_documents(
        files: list[UploadFile] = File(...),
        department: str | None = Form(default=None),
        classification: str = Form(default="internal"),
        user: dict = Depends(current_user),
    ) -> dict:
        anonymous = security.is_anonymous(user)
        actor = actor_for(user, "system")
        results: list[dict] = []
        for upload in files:
            filename = upload.filename or "unnamed"
            try:
                data = upload.file.read()
                requested_department = (department or "").strip().lower()
                if not requested_department:
                    requested_department = (
                        "general"
                        if anonymous or user.get("role") == "admin"
                        else str(user.get("department") or "general")
                    )
                allowed, reason = security.can_upload(user, requested_department, classification)
                if not allowed:
                    store.audit(
                        settings.db_path,
                        actor,
                        "document_upload",
                        {
                            "filename": filename,
                            "department": requested_department,
                            "classification": classification,
                        },
                        f"denied:{reason}",
                    )
                    results.append({"ok": False, "filename": filename, "error": reason})
                    continue
                outcome = ingest_bytes(
                    settings,
                    filename,
                    data,
                    provider=provider,
                    vector_store=vector_store,
                    department=requested_department,
                    classification=classification,
                    uploaded_by=actor,
                )
                store.audit(
                    settings.db_path,
                    actor,
                    "document_upload",
                    {
                        "filename": filename,
                        "doc_id": outcome["document"]["id"],
                        "duplicate": bool(outcome.get("duplicate")),
                        "department": requested_department,
                        "classification": classification,
                    },
                    "ok",
                )
                results.append({"ok": True, "filename": filename, **outcome})
            except (ValueError, EmbeddingError, VectorStoreError, RuntimeError) as exc:
                results.append({"ok": False, "filename": filename, "error": str(exc)})
            except Exception as exc:  # noqa: BLE001 - report per-file failure to the UI
                results.append(
                    {"ok": False, "filename": filename, "error": f"处理失败：{type(exc).__name__}"}
                )
            finally:
                upload.file.close()
        acl = security.user_acl(user)
        return {
            "results": results,
            "documents": store.list_documents(
                settings.db_path,
                departments=acl["departments"],
                classifications=acl["classifications"],
            ),
        }

    @app.delete("/api/documents/{doc_id}")
    def delete_document(doc_id: str, user: dict = Depends(current_user)) -> dict:
        document = store.get_document(settings.db_path, doc_id)
        if document is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        actor = actor_for(user)
        if not security.can_delete_document(user, document):
            store.audit(settings.db_path, actor, "document_delete", {"doc_id": doc_id}, "forbidden")
            raise HTTPException(status_code=403, detail="只有上传者或管理员可以删除该文档")
        try:
            vector_store.delete_document(doc_id)
        except VectorStoreError as exc:
            raise HTTPException(status_code=503, detail=f"向量库删除失败：{exc}") from exc
        if not store.delete_document(settings.db_path, doc_id):
            raise HTTPException(status_code=404, detail="文档不存在")
        store.audit(settings.db_path, actor, "document_delete", {"doc_id": doc_id}, "ok")
        return {"deleted": True, "id": doc_id}

    # ------------------------------------------------------------------- RAG
    @app.post("/api/query")
    def query(
        payload: QueryRequest,
        request: Request,
        user: dict = Depends(current_user),
    ) -> dict:
        enforce_rate(request, user)
        question = payload.question.strip()
        if not question:
            raise HTTPException(status_code=422, detail="问题不能为空")
        return run_query(
            settings,
            provider,
            vector_store,
            question,
            payload.top_k,
            actor=payload.actor or "demo-user",
            user=user,
        )

    @app.post("/api/query/stream")
    def query_stream(
        payload: QueryRequest,
        request: Request,
        user: dict = Depends(current_user),
    ) -> StreamingResponse:
        enforce_rate(request, user)
        question = payload.question.strip()
        if not question:
            raise HTTPException(status_code=422, detail="问题不能为空")

        def event_generator():
            try:
                for event in run_query_stream(
                    settings,
                    provider,
                    vector_store,
                    question,
                    payload.top_k,
                    actor=payload.actor or "demo-user",
                    user=user,
                ):
                    data = json.dumps(event["data"], ensure_ascii=False)
                    yield f"event: {event['event']}\ndata: {data}\n\n"
            except Exception as exc:  # noqa: BLE001 - emit terminal SSE error event
                error = {
                    "answer": f"流式请求出错：{type(exc).__name__}: {str(exc)[:160]}",
                    "mode": "error",
                    "citations": [],
                    "latency_ms": 0,
                }
                yield f"event: error\ndata: {json.dumps(error, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ----------------------------------------------------------- observability
    @app.get("/api/logs")
    def list_logs(limit: int = 20, user: dict = Depends(ops_user)) -> dict:
        return {"logs": observability.recent_logs(settings, max(1, min(limit, 200)))}

    @app.get("/api/stats")
    def get_stats(user: dict = Depends(ops_user)) -> dict:
        return observability.stats(settings)

    @app.post("/api/logs/{log_id}/feedback")
    def submit_feedback(
        log_id: str,
        payload: FeedbackRequest,
        user: dict = Depends(current_user),
    ) -> dict:
        updated = store.add_query_feedback(settings.db_path, log_id, payload.helpful, payload.comment)
        if not updated:
            raise HTTPException(status_code=404, detail="请求日志不存在")
        store.audit(
            settings.db_path,
            actor_for(user, payload.actor),
            "query_feedback",
            {"log_id": log_id, "helpful": payload.helpful},
            "up" if payload.helpful else "down",
        )
        return {
            "ok": True,
            "id": log_id,
            "feedback": "up" if payload.helpful else "down",
        }

    # ----------------------------------------------------------------- Agent
    @app.post("/api/agent/chat")
    def agent_chat(
        payload: AgentChatRequest,
        request: Request,
        user: dict = Depends(current_user),
    ) -> dict:
        enforce_rate(request, user)
        message = payload.message.strip()
        if not message:
            raise HTTPException(status_code=422, detail="消息不能为空")
        thread_id = _normalize_thread_id(payload.thread_id)
        try:
            return run_agent(
                settings,
                provider,
                vector_store,
                message,
                actor=payload.actor or "demo-user",
                user=user,
                thread_id=thread_id,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.post("/api/agent/confirm")
    def agent_confirm(
        payload: ConfirmRequest,
        user: dict = Depends(approver_user),
    ) -> dict:
        existing = store.get_pending_action(settings.db_path, payload.confirmation_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="确认单不存在")
        actor = actor_for(user, payload.actor)
        outcome = store.confirm_action(
            settings.db_path, payload.confirmation_id, payload.approve, actor
        )
        status = outcome.get("status")
        if status == "not_found":
            raise HTTPException(status_code=404, detail="确认单不存在")
        if status == "unsupported_tool":
            raise HTTPException(status_code=422, detail="不支持确认该类型的工具")
        outcome["message"] = CONFIRM_MESSAGES.get(status, status)
        if status in {"approved", "rejected", "expired"} and outcome.get("thread_id"):
            try:
                followup = resume_after_confirmation(
                    settings, provider, vector_store, outcome
                )
                if followup is not None:
                    outcome["followup"] = followup
            except Exception as exc:  # noqa: BLE001 - confirmation outcome is already final
                outcome["resume_warning"] = (
                    f"确认已处理，但后续总结生成失败：{type(exc).__name__}: {str(exc)[:120]}"
                )
        return outcome

    @app.get("/api/tickets")
    def list_tickets(limit: int = 50, user: dict = Depends(current_user)) -> dict:
        anonymous = security.is_anonymous(user)
        if anonymous or user.get("role") in {"admin", "approver"}:
            departments = None
        else:
            departments = [str(user.get("department") or "general")]
        return {"tickets": store.list_tickets(settings.db_path, max(1, min(limit, 200)), departments=departments)}

    @app.get("/api/audit")
    def list_audit(limit: int = 50, user: dict = Depends(ops_user)) -> dict:
        return {"audit": store.list_audit(settings.db_path, max(1, min(limit, 200)))}

    return app


app = create_app()
