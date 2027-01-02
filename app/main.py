"""FastAPI entrypoint for the enterprise knowledge base, contract review, incident copilot & workflow automation platform (v1.6).

v1.0: local login + RBAC, document/contract department & classification ACL
enforced in both Qdrant and BM25 retrieval, guardrails, rate limiting, daily
budget guard, multi-turn Agent threads with post-confirmation resume, SSE
streaming, and the contract review workflow (clause parsing, playbook rules,
PII redaction, LLM review + independent validator, executable revisions and
Word redline export).
"""
from __future__ import annotations

import json
import re
import secrets
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from fastapi import Body, Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import contracts as contract_service
from . import deploy_events, incident_data, incident_service, job_handlers, observability, security, store, tracing, workflow_service
from . import reranker as rerank_service
from .agent_service import resume_after_confirmation, run_agent
from .config import Settings
from .embeddings import EmbeddingError, build_embedding_provider
from .index import ensure_index, index_status, make_vector_store
from .ingest import ingest_bytes
from .query_service import run_query, run_query_stream
from .rate_limit import RateLimiter
from .vector_store import VectorStoreError
from .workflow_engine import WorkflowError, WorkflowNotFound, WorkflowStateError

STATIC_DIR = Path(__file__).resolve().parent / "static"
THREAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=60)
    password: str = Field(..., min_length=1, max_length=200)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=200)
    new_password: str = Field(..., min_length=8, max_length=200)


class AdminCreateUserRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=32)
    password: str = Field(..., min_length=8, max_length=200)
    role: str = Field(default="member", max_length=24)
    department: str = Field(default="general", max_length=32)
    clearance: str = Field(default="internal", max_length=24)
    display_name: str = Field(default="", max_length=60)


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


class ContractDecisionRequest(BaseModel):
    decision: str = Field(..., pattern="^(accepted|rejected|pending)$")
    note: str | None = Field(default=None, max_length=500)


class WorkflowRunRequest(BaseModel):
    inputs: dict = Field(default_factory=dict)
    title: str | None = Field(default=None, max_length=120)
    idempotency_key: str | None = Field(default=None, max_length=80)


class WorkflowDecisionRequest(BaseModel):
    approved: bool
    note: str | None = Field(default=None, max_length=500)
    node_id: str | None = Field(default=None, max_length=60)


class IncidentChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    actor: str | None = Field(default=None, max_length=60)
    thread_id: str | None = Field(default=None, max_length=64)
    scenario: str | None = Field(default=None, max_length=60)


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
    bootstrapped: dict = {}
    if settings.auth_required and store.count_users(settings.db_path) == 0:
        # P0-4: demo accounts are opt-in. Without them either an explicit
        # bootstrap admin from env (APP_ADMIN_USERNAME/APP_ADMIN_PASSWORD) or
        # scripts/create_user.py is required before anyone can log in.
        if settings.seed_demo_users:
            bootstrapped["demo_users"] = security.seed_demo_users(settings.db_path)
        elif settings.admin_bootstrap_username and settings.admin_bootstrap_password:
            try:
                security.bootstrap_admin(
                    settings.db_path,
                    settings.admin_bootstrap_username,
                    settings.admin_bootstrap_password,
                )
                bootstrapped["admin"] = settings.admin_bootstrap_username
            except ValueError as exc:
                bootstrapped["admin_error"] = str(exc)
        else:
            bootstrapped["admin"] = None
            print(
                "[bootstrap] users 表为空：请设置 APP_SEED_DEMO_USERS=1（仅本地演示）或 "
                "APP_ADMIN_USERNAME/APP_ADMIN_PASSWORD，或运行 scripts/create_user.py 初始化管理员"
            )
    startup_summary = job_handlers.startup(settings)
    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    index_info = ensure_index(settings, provider, vector_store)
    limiter = RateLimiter()

    app = FastAPI(
        title="企业知识库、合同审核与故障助手平台",
        description=(
            "企业知识库、LangGraph Agent、合同审核、故障响应 Copilot 与流程自动化平台 v1.6.0：本地登录/RBAC（含法务复核角色）、Cookie 会话 + CSRF、"
            "文档与合同部门/密级过滤、工具授权与人工确认、多轮会话、SSE 流式回答、合同条款解析与规则审查、"
            "可执行修订与 Word 修订稿导出、独立校验、PII 脱敏、异步审查任务、版本对比与规则统计；"
            "故障助手提供指标/日志/变更/Runbook 证据收集、结构化诊断与证据校验、故障工单人工确认和复盘导出；"
            "流程自动化提供 YAML/JSON DAG 工作流引擎：拓扑排序、条件分支、重试与幂等键、人工审批门挂起/恢复（TTL）、节点超时、崩溃恢复、步骤快照与事件日志；" 
            "v1.6 补齐最近变更数据源（CI/CD 部署事件 webhook → deploy_events，Prometheus 模式下可关联发布与故障）、投毒红队扩容（10 类攻击用例：定界符伪造/零宽/双向控制符/全角/角色扮演/工具伪造/外链外泄/英文/Base64；NFKC 尖括号折叠与伪造定界符转义、提示禁止复述可疑指令与凭据）、golden 集扩到 101 题（89 可答 + 12 拒答）；v1.5 含 Spotlighting 数据边界、父子块 small-to-big、rerank 三级降级链、LLM-as-judge 三指标门禁、Prometheus/Loki 只读遥测与 Alertmanager webhook、生产 compose 与自托管 Langfuse；v1.4/v1.3 含 rerank/面包屑/拒答红队/OTel/任务队列/检查点/账号基线。"
        ),
        version="1.6.0",
    )
    app.state.settings = settings
    app.state.provider = provider
    app.state.vector_store = vector_store
    app.state.index_info = index_info
    app.state.limiter = limiter
    app.state.bootstrap = bootstrapped
    app.state.startup_summary = startup_summary

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # ------------------------------------------------------------------ auth
    def current_user(request: Request, authorization: str | None = Header(default=None)) -> dict:
        if not settings.auth_required:
            return {
                "username": None,
                "display_name": "匿名演示",
                "role": "admin",
                "department": None,
                "clearance": "confidential",
                "anonymous": True,
            }
        bearer = _bearer_token(authorization)
        cookie_token = request.cookies.get(settings.session_cookie_name)
        token = bearer or cookie_token
        if not token:
            raise HTTPException(
                status_code=401,
                detail="未登录或会话已过期，请先登录",
                headers={"WWW-Authenticate": "Bearer"},
            )
        # P0-4 CSRF: cookie-authenticated state-changing requests must echo the
        # non-HttpOnly app_csrf cookie in the X-CSRF-Token header (double submit).
        # Pure Bearer-token API clients are exempt (they never send cookies).
        if not bearer and request.method.upper() not in {"GET", "HEAD", "OPTIONS"}:
            if not security.verify_csrf(
                request.cookies.get(settings.csrf_cookie_name),
                request.headers.get("x-csrf-token"),
            ):
                raise HTTPException(
                    status_code=403,
                    detail="CSRF 校验失败：缺少或无效的 X-CSRF-Token 请求头",
                )
        user = security.resolve_session(settings.db_path, token)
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

    def contract_ops_user(user: dict = Depends(current_user)) -> dict:
        if not security.can_view_contract_analytics(user):
            raise HTTPException(status_code=403, detail="只有法务复核人、审批人或管理员可以查看审查统计")
        return user

    def admin_user(user: dict = Depends(current_user)) -> dict:
        if security.is_anonymous(user) or user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="只有管理员可以执行该操作")
        return user

    def _set_auth_cookies(response: Response, session: dict, request: Request) -> str:
        ttl = max(60, int(settings.session_ttl_seconds))
        response.set_cookie(
            settings.session_cookie_name,
            session["token"],
            max_age=ttl,
            httponly=True,
            samesite="lax",
            secure=settings.cookie_secure,
            path="/",
        )
        csrf = request.cookies.get(settings.csrf_cookie_name) or secrets.token_urlsafe(24)
        response.set_cookie(
            settings.csrf_cookie_name,
            csrf,
            max_age=ttl,
            httponly=False,
            samesite="lax",
            secure=settings.cookie_secure,
            path="/",
        )
        return csrf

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
    def login(payload: LoginRequest, request: Request, response: Response) -> dict:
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
        username = (payload.username or "").strip().lower()
        existing = store.get_user(settings.db_path, username)
        if existing and security.is_locked(existing):
            remaining = security.lock_remaining_seconds(existing)
            store.audit(
                settings.db_path, username[:60], "auth_login",
                {"username": username[:60], "reason": "locked"}, "locked",
            )
            raise HTTPException(
                status_code=429,
                detail="登录失败次数过多，账号已临时锁定，请稍后再试",
                headers={"Retry-After": str(remaining)},
            )
        user = security.authenticate(settings.db_path, payload.username, payload.password)
        if not user:
            locked_now = False
            if existing and existing.get("active"):
                state = security.record_login_failure(
                    settings.db_path,
                    username,
                    max_failures=settings.login_max_failures,
                    lockout_seconds=settings.login_lockout_seconds,
                )
                locked_now = bool(state.get("locked_until"))
            store.audit(
                settings.db_path,
                (payload.username or "unknown")[:60],
                "auth_login",
                {"username": (payload.username or "")[:60], "locked_now": locked_now},
                "failed",
            )
            if locked_now:
                raise HTTPException(
                    status_code=429,
                    detail="登录失败次数过多，账号已临时锁定，请稍后再试",
                    headers={"Retry-After": str(settings.login_lockout_seconds)},
                )
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        store.clear_login_failures(settings.db_path, user["username"])
        session = security.create_session(
            settings.db_path, user["username"], settings.session_ttl_seconds
        )
        _set_auth_cookies(response, session, request)
        store.audit(
            settings.db_path, user["username"], "auth_login",
            {"ip": ip, "auth_scheme": "cookie+bearer"}, "ok",
        )
        return {
            "token": session["token"],
            "expires_at": session["expires_at"],
            "user": security.public_user(user),
        }

    @app.post("/api/auth/logout")
    def logout(
        request: Request,
        response: Response,
        authorization: str | None = Header(default=None),
        user: dict = Depends(current_user),
    ) -> dict:
        token = _bearer_token(authorization) or request.cookies.get(settings.session_cookie_name)
        security.revoke_session(settings.db_path, token or "")
        response.delete_cookie(settings.session_cookie_name, path="/")
        response.delete_cookie(settings.csrf_cookie_name, path="/")
        if not security.is_anonymous(user):
            store.audit(settings.db_path, user["username"], "auth_logout", {}, "ok")
        return {"ok": True}

    @app.get("/api/auth/me")
    def me(user: dict = Depends(current_user)) -> dict:
        return {
            "user": security.public_user(user),
            "anonymous": security.is_anonymous(user),
            "auth_scheme": "bearer_or_cookie" if settings.auth_required else "disabled_demo",
        }

    @app.post("/api/auth/change-password")
    def change_password(
        payload: ChangePasswordRequest,
        request: Request,
        response: Response,
        user: dict = Depends(current_user),
    ) -> dict:
        if security.is_anonymous(user):
            raise HTTPException(status_code=400, detail="匿名演示模式不支持修改密码")
        ok, message = security.change_password(
            settings.db_path, user["username"], payload.current_password, payload.new_password
        )
        if not ok:
            store.audit(
                settings.db_path, user["username"], "auth_change_password", {}, "denied"
            )
            raise HTTPException(status_code=400, detail=message)
        session = security.create_session(
            settings.db_path, user["username"], settings.session_ttl_seconds
        )
        _set_auth_cookies(response, session, request)
        store.audit(settings.db_path, user["username"], "auth_change_password", {}, "ok")
        return {"ok": True, "token": session["token"], "expires_at": session["expires_at"]}

    # ------------------------------------------------------- account admin (P0-4)
    def _admin_user_view(item: dict) -> dict:
        locked = security.is_locked(item)
        return {
            "username": item.get("username"),
            "display_name": item.get("display_name"),
            "role": item.get("role"),
            "department": item.get("department"),
            "clearance": item.get("clearance"),
            "active": bool(item.get("active")),
            "failed_attempts": int(item.get("failed_attempts") or 0),
            "locked": locked,
            "locked_until": item.get("locked_until"),
            "password_changed_at": item.get("password_changed_at"),
            "created_at": item.get("created_at"),
        }

    @app.get("/api/admin/users")
    def admin_list_users(user: dict = Depends(admin_user)) -> dict:
        return {
            "users": [_admin_user_view(item) for item in store.list_users(settings.db_path)],
            "password_policy": "至少 8 位且同时包含字母和数字",
        }

    @app.post("/api/admin/users")
    def admin_create_user(payload: AdminCreateUserRequest, user: dict = Depends(admin_user)) -> dict:
        try:
            created = security.create_account(
                settings.db_path,
                username=payload.username,
                password=payload.password,
                role=payload.role,
                department=payload.department,
                clearance=payload.clearance,
                display_name=payload.display_name or payload.username,
            )
        except ValueError as exc:
            message = str(exc)
            status_code = 409 if "已存在" in message else 422
            raise HTTPException(status_code=status_code, detail=message) from exc
        store.audit(
            settings.db_path, user["username"], "admin_create_user",
            {"username": created["username"], "role": created["role"]}, "ok",
        )
        raw = store.get_user(settings.db_path, created["username"]) or created
        return {"user": _admin_user_view(raw)}

    @app.post("/api/admin/users/{username}/disable")
    def admin_disable_user(username: str, user: dict = Depends(admin_user)) -> dict:
        target = str(username or "").strip().lower()
        if target == user.get("username"):
            raise HTTPException(status_code=400, detail="不能禁用当前登录的管理员自己")
        if not store.set_user_active(settings.db_path, target, False):
            raise HTTPException(status_code=404, detail="用户不存在")
        revoked = store.delete_user_sessions(settings.db_path, target)
        store.audit(
            settings.db_path, user["username"], "admin_disable_user",
            {"username": target, "revoked_sessions": revoked}, "ok",
        )
        raw = store.get_user(settings.db_path, target) or {}
        return {"user": _admin_user_view(raw), "revoked_sessions": revoked}

    @app.post("/api/admin/users/{username}/enable")
    def admin_enable_user(username: str, user: dict = Depends(admin_user)) -> dict:
        target = str(username or "").strip().lower()
        if store.get_user(settings.db_path, target) is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        store.set_user_active(settings.db_path, target, True)
        store.clear_login_failures(settings.db_path, target)
        store.audit(settings.db_path, user["username"], "admin_enable_user", {"username": target}, "ok")
        raw = store.get_user(settings.db_path, target) or {}
        return {"user": _admin_user_view(raw)}

    @app.post("/api/admin/users/{username}/unlock")
    def admin_unlock_user(username: str, user: dict = Depends(admin_user)) -> dict:
        target = str(username or "").strip().lower()
        if store.get_user(settings.db_path, target) is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        store.clear_login_failures(settings.db_path, target)
        store.audit(settings.db_path, user["username"], "admin_unlock_user", {"username": target}, "ok")
        raw = store.get_user(settings.db_path, target) or {}
        return {"user": _admin_user_view(raw)}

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

    def _workflow_definitions_safe() -> list[dict]:
        try:
            items = workflow_service.list_workflows(settings)
        except Exception:  # noqa: BLE001 - broken definitions must not break health
            return []
        return [
            {key: item[key] for key in ("id", "name", "version", "hash", "node_count", "description")}
            for item in items
        ]

    @app.get("/api/health")
    def health() -> dict:
        status = index_status(settings, provider, vector_store)
        return {
            "status": "ok",
            "version": "1.6.0",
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
                "seed_demo_users": settings.seed_demo_users,
                "cookie_auth": {
                    "enabled": settings.auth_required,
                    "session_cookie": settings.session_cookie_name,
                    "http_only": True,
                    "same_site": "lax",
                    "secure": settings.cookie_secure,
                    "csrf": "double_submit_header_X-CSRF-Token",
                },
                "login_lockout": {
                    "max_failures": settings.login_max_failures,
                    "lockout_seconds": settings.login_lockout_seconds,
                },
                "password_policy": "至少 8 位且同时包含字母和数字",
                "audit_retention_days": settings.audit_retention_days,
                "query_log_retention_days": settings.query_log_retention_days,
                "log_redaction": "audit/query logs scrub sk-* / ghp_* / bearer / password fields",
            },
            "jobs": {
                "queue": "sqlite_jobs (BEGIN IMMEDIATE claim + lease/heartbeat)",
                "worker": "in-process thread (lazy) or standalone `python -m app.jobs`",
                "kinds": sorted(job_handlers.default_handlers(settings).keys()),
                "lease_seconds": settings.job_lease_seconds,
                "max_attempts": settings.job_max_attempts,
                "counts": store.count_jobs(settings.db_path),
                "endpoints": {"list": "GET /api/jobs"},
            },
            "checkpointing": {
                "enabled": True,
                "saver": "langgraph.checkpoint.sqlite.SqliteSaver",
                "graph_thread_key": "actor:session",
                "durability": "sync",
                "retention_days": settings.checkpoint_retention_days,
                "keep_latest_per_thread": settings.checkpoint_keep_latest,
                "used_by": ["agent", "incident_copilot"],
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
            "retrieval": "hybrid_rrf(bm25 + qdrant cosine) + acl_filter + thresholds + cross-encoder rerank chain + small-to-big parents",
            "spotlighting": {
                "enabled": settings.spotlighting,
                "markers": ["<<检索资料开始/结束>>", "<<工具数据开始/结束>>", "<资料n> 行前缀"],
                "zero_width_sanitized": True,
            },
            "parents": {
                "enabled": settings.parent_retrieval,
                "parent_chunk_size": settings.parent_chunk_size,
                "parent_overlap": settings.parent_overlap,
                "context_max_chars": settings.context_max_chars,
            },
            "telemetry": {
                "provider": settings.telemetry_provider,
                "prometheus_configured": bool(settings.prometheus_url),
                "loki_configured": bool(settings.loki_url),
                "read_only": True,
                "alert_webhook_enabled": bool(settings.alert_webhook_secret),
                "alert_webhook": "POST /api/incident/alerts/webhook (X-Alertmanager-Token)",
                "deploy_webhook_enabled": bool(settings.deploy_webhook_secret),
                "deploy_webhook": "POST /api/incident/deployments (X-Deploy-Token)",
                "changes_source": (
                    "deploy_events table (CI webhook)" if settings.telemetry_provider == "prometheus"
                    else "simulated_telemetry_fixture"
                ),
            },
            "rerank": {
                "provider": settings.rerank_provider,
                "resolved_provider": rerank_service.build_reranker(settings).primary_backend,
                "model": settings.rerank_model,
                "candidate_k": settings.rerank_candidate_k,
                "fallback": "RRF order on error/missing key",
            },
            "tracing": tracing.health_info(settings),
            "streaming": "sse:/api/query/stream",
            "contract_review": {
                "enabled": True,
                "contract_types": contract_service.list_available_contract_types(),
                "stances": contract_service.STANCES,
                "default_contract_type": contract_service.DEFAULT_CONTRACT_TYPE,
                "max_chars_per_review": settings.contract_max_chars,
                "disclaimer": contract_service.DISCLAIMER,
                "pii_redaction": settings.contract_pii_redaction,
                "llm_verifier": settings.contract_verify_llm,
                "json_retries": settings.contract_json_retries,
                "actions": list(contract_service.ACTIONS),
                "negotiation_tiers": contract_service.TIER_LABELS,
                "review_roles": ["legal_reviewer", "approver", "admin"],
                "endpoints": {
                    "upload": "POST /api/contracts",
                    "list": "GET /api/contracts",
                    "detail": "GET /api/contracts/{id}",
                    "review": "POST /api/contracts/{id}/review?force=true",
                    "review_async": "POST /api/contracts/{id}/review/async?force=true",
                    "review_job": "GET /api/contracts/review-jobs/{job_id}",
                    "review_job_events": "GET /api/contracts/review-jobs/{job_id}/events",
                    "decision": "POST /api/contracts/{id}/findings/{finding_id}/decision",
                    "report": "GET /api/contracts/{id}/report",
                    "redline_docx": "GET /api/contracts/{id}/redline.docx",
                    "diff": "GET /api/contracts/{id}/diff?against={other_id}",
                    "analytics": "GET /api/contracts/analytics",
                },
            },
            "incident_copilot": {
                "enabled": True,
                "workflow": "langgraph: tool loop -> structured diagnosis -> evidence validation -> optional ticket confirmation -> postmortem",
                "tools": list(incident_service.TOOL_NAMES),
                "services": [item["service"] for item in incident_data.list_services()],
                "scenarios": [item["scenario"] for item in incident_data.list_scenarios()],
                "default_scenario": settings.incident_default_scenario,
                "scenario_isolation": "one simulated scenario at a time; non-target services stay at baseline",
                "telemetry": "simulated fixtures (incident_data.py); replace with real metrics/logs/change APIs",
                "evidence_grounding": "hypotheses must cite existing evidence_id; ungrounded hypotheses are dropped and counted",
                "write_action": "create_ticket requires approver/admin confirmation (reuses /api/agent/confirm)",
                "postmortem": "GET /api/incidents/{run_id}/postmortem",
                "endpoints": {
                    "chat": "POST /api/incident/chat",
                    "runs": "GET /api/incidents",
                    "run": "GET /api/incidents/{run_id}",
                    "postmortem": "GET /api/incidents/{run_id}/postmortem",
                    "telemetry_services": "GET /api/incident/telemetry/services",
                    "telemetry_snapshot": "GET /api/incident/telemetry/services/{service}",
                },
            },
            "workflow_automation": {
                "enabled": True,
                "engine": "sqlite-backed DAG engine (app/workflow_engine.py)",
                "features": [
                    "yaml_dag_definitions",
                    "topological_order",
                    "cycle_detection",
                    "condition_branching",
                    "run_if_guards",
                    "skip_propagation",
                    "retry_with_idempotency_key",
                    "durable_approval_gates",
                    "run_resume",
                    "step_snapshots",
                    "append_only_events",
                    "node_timeout",
                    "gate_ttl_expiry",
                    "crash_recovery",
                    "effect_idempotency_registry",
                ],
                "definitions": _workflow_definitions_safe(),
                "gate_roles_default": ["legal_reviewer", "approver", "admin"],
                "endpoints": {
                    "list": "GET /api/workflows",
                    "detail": "GET /api/workflows/{workflow_id}",
                    "start": "POST /api/workflows/{workflow_id}/runs",
                    "runs": "GET /api/workflow-runs",
                    "run": "GET /api/workflow-runs/{run_id}",
                    "decision": "POST /api/workflow-runs/{run_id}/decision",
                    "cancel": "POST /api/workflow-runs/{run_id}/cancel",
                },
            },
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

    # ------------------------------------------------------- contract review v0.6
    def _visible_contract_or_404(contract_id: str, user: dict) -> dict:
        contract = store.get_contract(settings.db_path, contract_id)
        if contract is None:
            raise HTTPException(status_code=404, detail="合同不存在")
        if not security.can_view_document(user, contract):
            store.audit(
                settings.db_path,
                actor_for(user),
                "contract_view",
                {"contract_id": contract_id},
                "forbidden",
            )
            raise HTTPException(status_code=403, detail="无权访问该合同（受部门或密级限制）")
        return contract

    @app.get("/api/contracts")
    def list_contracts(user: dict = Depends(current_user)) -> dict:
        acl = security.user_acl(user)
        rows = store.list_contracts(
            settings.db_path,
            departments=acl["departments"],
            classifications=acl["classifications"],
        )
        return {
            "contracts": contract_service.list_contracts_with_status(settings, rows),
            "types": contract_service.list_available_contract_types(),
            "stances": contract_service.STANCES,
            "disclaimer": contract_service.DISCLAIMER,
        }

    @app.get("/api/contracts/analytics")
    def contract_analytics(user: dict = Depends(contract_ops_user)) -> dict:
        return store.contract_review_analytics(settings.db_path)

    @app.post("/api/contracts")
    def upload_contract(
        request: Request,
        file: UploadFile = File(...),
        contract_type: str = Form(default=contract_service.DEFAULT_CONTRACT_TYPE),
        stance: str = Form(default="party_a"),
        department: str | None = Form(default=None),
        classification: str = Form(default="internal"),
        previous_contract_id: str | None = Form(default=None),
        user: dict = Depends(current_user),
    ) -> dict:
        enforce_rate(request, user)
        anonymous = security.is_anonymous(user)
        actor = actor_for(user, "system")
        filename = file.filename or "contract.txt"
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
                "contract_upload",
                {
                    "filename": filename,
                    "department": requested_department,
                    "classification": classification,
                },
                f"denied:{reason}",
            )
            raise HTTPException(status_code=403, detail=reason)
        previous_id = (previous_contract_id or "").strip() or None
        if previous_id:
            _visible_contract_or_404(previous_id, user)
        try:
            data = file.file.read()
            outcome = contract_service.ingest_contract(
                settings,
                filename,
                data,
                contract_type=contract_type,
                stance=stance,
                department=requested_department,
                classification=classification,
                uploaded_by=actor,
                previous_contract_id=previous_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        finally:
            file.file.close()
        return outcome

    @app.get("/api/contracts/{contract_id}")
    def get_contract(contract_id: str, user: dict = Depends(current_user)) -> dict:
        contract = _visible_contract_or_404(contract_id, user)
        return contract_service.contract_detail(settings, contract)

    @app.post("/api/contracts/{contract_id}/review")
    def review_contract(
        contract_id: str,
        request: Request,
        force: bool = Query(default=False),
        user: dict = Depends(current_user),
    ) -> dict:
        enforce_rate(request, user)
        contract = _visible_contract_or_404(contract_id, user)
        return contract_service.run_contract_review(
            settings, contract, actor=actor_for(user), force=force
        )

    @app.post("/api/contracts/{contract_id}/review/async")
    def review_contract_async(
        contract_id: str,
        request: Request,
        force: bool = Query(default=False),
        user: dict = Depends(current_user),
    ) -> dict:
        enforce_rate(request, user)
        contract = _visible_contract_or_404(contract_id, user)
        job = contract_service.start_contract_review_job(
            settings, contract, actor=actor_for(user), force=force
        )
        store.audit(
            settings.db_path,
            actor_for(user),
            "contract_review_job",
            {"contract_id": contract_id, "job_id": job.get("id"), "force": force},
            "queued",
        )
        return {"job": job}

    def _visible_job_or_404(job_id: str, user: dict) -> dict:
        job = store.get_contract_job(settings.db_path, job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="审查任务不存在")
        _visible_contract_or_404(job["contract_id"], user)
        return job

    @app.get("/api/contracts/review-jobs/{job_id}")
    def get_review_job(job_id: str, user: dict = Depends(current_user)) -> dict:
        job = _visible_job_or_404(job_id, user)
        return {"job": job}

    @app.get("/api/contracts/review-jobs/{job_id}/events")
    def review_job_events(job_id: str, user: dict = Depends(current_user)) -> StreamingResponse:
        _visible_job_or_404(job_id, user)

        def event_stream():
            last_snapshot = None
            deadline = time.time() + 600
            while True:
                job = store.get_contract_job(settings.db_path, job_id)
                if job is None:
                    yield "event: error\ndata: {\"detail\":\"任务不存在\"}\n\n"
                    return
                snapshot = (job["status"], job["stage"], job["progress"], job["message"], job.get("review_id"))
                if snapshot != last_snapshot:
                    last_snapshot = snapshot
                    payload = {
                        "id": job["id"],
                        "status": job["status"],
                        "stage": job["stage"],
                        "progress": job["progress"],
                        "message": job["message"],
                        "review_id": job.get("review_id"),
                        "error": job.get("error"),
                    }
                    event = "done" if job["status"] == "completed" else ("error" if job["status"] == "failed" else "progress")
                    yield f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    if job["status"] in {"completed", "failed"}:
                        return
                if time.time() > deadline:
                    yield "event: error\ndata: {\"detail\":\"等待超时\"}\n\n"
                    return
                time.sleep(0.4)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/contracts/{contract_id}/findings/{finding_id}/decision")
    def decide_contract_finding(
        contract_id: str,
        finding_id: int,
        payload: ContractDecisionRequest,
        user: dict = Depends(current_user),
    ) -> dict:
        contract = _visible_contract_or_404(contract_id, user)
        actor = actor_for(user)
        if not security.can_review_contract(user):
            store.audit(
                settings.db_path,
                actor,
                "contract_finding_decision",
                {"contract_id": contract_id, "finding_id": int(finding_id), "decision": payload.decision},
                "forbidden",
            )
            raise HTTPException(status_code=403, detail="只有法务复核人、审批人或管理员可以复核合同发现")
        updated = contract_service.decide_finding(
            settings,
            contract,
            finding_id,
            decision=payload.decision,
            note=payload.note,
            actor=actor,
        )
        if updated is None:
            raise HTTPException(status_code=404, detail="审查发现不存在")
        return {"ok": True, "finding": updated}

    @app.get("/api/contracts/{contract_id}/redline.docx")
    def contract_redline_docx(
        contract_id: str,
        include_pending: bool = Query(default=True),
        only_accepted: bool = Query(default=False),
        user: dict = Depends(current_user),
    ) -> Response:
        contract = _visible_contract_or_404(contract_id, user)
        actor = actor_for(user)
        try:
            content = contract_service.build_redline(
                settings, contract, include_pending=include_pending, only_accepted=only_accepted
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store.audit(
            settings.db_path,
            actor,
            "contract_redline_export",
            {"contract_id": contract_id, "include_pending": include_pending, "only_accepted": only_accepted,
             "bytes": len(content)},
            "ok",
        )
        stem = Path(contract["filename"]).stem[:60] or "contract"
        disposition = f"attachment; filename*=UTF-8''{quote(stem + '-redlined.docx')}"
        return Response(
            content=content,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": disposition},
        )

    @app.get("/api/contracts/{contract_id}/diff")
    def contract_diff(
        contract_id: str,
        against: str | None = Query(default=None),
        user: dict = Depends(current_user),
    ) -> dict:
        contract = _visible_contract_or_404(contract_id, user)
        other_id = (against or contract.get("previous_contract_id") or "").strip()
        if not other_id:
            raise HTTPException(status_code=422, detail="未指定对比版本：请传入 against 或先为合同设置上一版本")
        if other_id == contract_id:
            raise HTTPException(status_code=422, detail="不能与自身对比")
        other = _visible_contract_or_404(other_id, user)
        result = contract_service.diff_contracts(settings, other, contract)
        store.audit(
            settings.db_path,
            actor_for(user),
            "contract_diff",
            {"contract_id": contract_id, "against": other_id, "counts": result["counts"]},
            "ok",
        )
        return result

    @app.get("/api/contracts/{contract_id}/report")
    def contract_report(contract_id: str, user: dict = Depends(current_user)) -> Response:
        contract = _visible_contract_or_404(contract_id, user)
        actor = actor_for(user)
        markdown = contract_service.build_report_markdown(settings, contract, generated_by=actor)
        store.audit(settings.db_path, actor, "contract_report", {"contract_id": contract_id}, "ok")
        stem = Path(contract["filename"]).stem[:60] or "contract"
        disposition = f"attachment; filename*=UTF-8''{quote(stem + '-review-report.md')}"
        return Response(
            content=markdown,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": disposition},
        )

    @app.delete("/api/contracts/{contract_id}")
    def delete_contract(contract_id: str, user: dict = Depends(current_user)) -> dict:
        contract = store.get_contract(settings.db_path, contract_id)
        if contract is None:
            raise HTTPException(status_code=404, detail="合同不存在")
        actor = actor_for(user)
        if not security.can_delete_document(user, contract):
            store.audit(settings.db_path, actor, "contract_delete", {"contract_id": contract_id}, "forbidden")
            raise HTTPException(status_code=403, detail="只有上传者或管理员可以删除该合同")
        store.delete_contract(settings.db_path, contract_id)
        store.audit(
            settings.db_path,
            actor,
            "contract_delete",
            {"contract_id": contract_id, "filename": contract["filename"]},
            "ok",
        )
        return {"deleted": True, "id": contract_id}

    # ------------------------------------------------------ incident copilot v1.1
    def _visible_incident_or_404(run_id: str, user: dict) -> dict:
        run = store.get_incident_run(settings.db_path, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="故障排查记录不存在")
        privileged = security.is_anonymous(user) or user.get("role") in {"approver", "admin"}
        if not privileged and run.get("actor") != user.get("username"):
            store.audit(
                settings.db_path,
                actor_for(user),
                "incident_view",
                {"run_id": run_id},
                "forbidden",
            )
            raise HTTPException(status_code=403, detail="无权查看他人的故障排查记录")
        return run

    @app.post("/api/incident/chat")
    def incident_chat(
        payload: IncidentChatRequest,
        request: Request,
        user: dict = Depends(current_user),
    ) -> dict:
        enforce_rate(request, user)
        message = payload.message.strip()
        if not message:
            raise HTTPException(status_code=422, detail="消息不能为空")
        thread_id = _normalize_thread_id(payload.thread_id)
        try:
            return incident_service.run_incident(
                settings,
                provider,
                vector_store,
                message,
                actor=payload.actor or "demo-user",
                user=user,
                thread_id=thread_id,
                scenario=payload.scenario,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    @app.get("/api/incident/telemetry/services")
    def incident_telemetry_services(user: dict = Depends(current_user)) -> dict:
        return {
            "services": incident_data.list_services(),
            "scenarios": incident_data.list_scenarios(),
            "data_source": "simulated_telemetry_fixture",
            "hint": "替换 incident_data.py 为真实监控/日志/变更系统客户端即可接入真实环境",
        }

    @app.get("/api/incident/telemetry/services/{service}")
    def incident_telemetry_snapshot(
        service: str,
        window_minutes: int = Query(default=15, ge=1, le=240),
        scenario: str | None = Query(default=None),
        user: dict = Depends(current_user),
    ) -> dict:
        key = incident_data.normalize_service(service)
        if not key:
            raise HTTPException(status_code=404, detail="未知服务")
        return incident_data.telemetry_snapshot(key, window_minutes, scenario=scenario)

    @app.get("/api/incidents")
    def list_incidents(
        limit: int = Query(default=20, ge=1, le=100),
        user: dict = Depends(current_user),
    ) -> dict:
        privileged = security.is_anonymous(user) or user.get("role") in {"approver", "admin"}
        actor = None if privileged else user.get("username")
        runs = store.list_incident_runs(settings.db_path, limit=limit, actor=actor)
        items = []
        for run in runs:
            diagnosis = run.get("diagnosis") or {}
            items.append(
                {
                    "id": run["id"],
                    "created_at": run.get("created_at"),
                    "actor": run.get("actor"),
                    "question": run.get("question"),
                    "service": run.get("service"),
                    "status": run.get("status"),
                    "severity": run.get("severity"),
                    "summary": run.get("summary"),
                    "hypotheses": len(diagnosis.get("hypotheses") or []),
                    "evidence_count": len(run.get("evidence") or []),
                }
            )
        return {"incidents": items}

    @app.get("/api/incidents/{run_id}")
    def get_incident(run_id: str, user: dict = Depends(current_user)) -> dict:
        return _visible_incident_or_404(run_id, user)

    @app.get("/api/incidents/{run_id}/postmortem")
    def incident_postmortem(run_id: str, user: dict = Depends(current_user)) -> Response:
        run = _visible_incident_or_404(run_id, user)
        markdown = incident_service.build_postmortem(run)
        store.audit(
            settings.db_path,
            actor_for(user),
            "incident_postmortem",
            {"run_id": run_id, "service": run.get("service")},
            "ok",
        )
        disposition = f"attachment; filename*=UTF-8''{quote('incident-' + run_id + '-postmortem.md')}"
        return Response(
            content=markdown,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": disposition},
        )


    @app.get("/api/jobs")
    def list_jobs(
        status: str | None = Query(default=None),
        kind: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
        user: dict = Depends(ops_user),
    ) -> dict:
        rows = store.list_jobs(settings.db_path, status=status, kind=kind, limit=limit)
        return {
            "jobs": [
                {
                    "id": item["id"],
                    "kind": item["kind"],
                    "status": item["status"],
                    "attempts": item["attempts"],
                    "max_attempts": item["max_attempts"],
                    "run_after": item.get("run_after"),
                    "lease_owner": item.get("lease_owner"),
                    "last_error": item.get("last_error"),
                    "created_at": item.get("created_at"),
                    "finished_at": item.get("finished_at"),
                }
                for item in rows
            ],
            "counts": store.count_jobs(settings.db_path),
        }

    # ------------------------------------------------- alert webhook (v1.5 P1-4)
    @app.post("/api/incident/alerts/webhook")
    def incident_alert_webhook(request: Request, payload: dict | None = Body(default=None)) -> dict:
        """Alertmanager-style webhook -> deterministic offline triage run.

        Disabled unless APP_ALERT_WEBHOOK_SECRET is set; authenticated via
        X-Alertmanager-Token / X-Webhook-Token; strictly read-only (the run is
        a triage draft, remediation stays behind the approval pipeline).
        """
        if not settings.alert_webhook_secret:
            raise HTTPException(status_code=503, detail="告警 webhook 未启用：请设置 APP_ALERT_WEBHOOK_SECRET")
        token = request.headers.get("x-alertmanager-token") or request.headers.get("x-webhook-token") or ""
        if not token or not secrets.compare_digest(token, settings.alert_webhook_secret):
            store.audit(settings.db_path, "alert-webhook", "incident_alert_webhook", {}, "forbidden")
            raise HTTPException(status_code=401, detail="无效的 webhook 凭据")
        ip = request.client.host if request.client else "unknown"
        allowed, retry_after = limiter.allow(f"webhook:{ip}", 60)
        if not allowed:
            raise HTTPException(status_code=429, detail="告警过于频繁",
                                headers={"Retry-After": str(max(1, int(retry_after) + 1))})
        payload = payload or {}
        alerts = payload.get("alerts") or []
        if not isinstance(alerts, list) or not alerts:
            raise HTTPException(status_code=422, detail="缺少 alerts 数组")
        accepted: list[dict] = []
        skipped: list[dict] = []
        for alert in alerts[:5]:
            if not isinstance(alert, dict):
                continue
            labels = alert.get("labels") or {}
            annotations = alert.get("annotations") or {}
            summary = str(annotations.get("summary") or labels.get("alertname") or "未命名告警")[:200]
            service_raw = str(labels.get("service") or labels.get("instance") or summary)
            service = incident_data.normalize_service(service_raw)
            if settings.telemetry_provider != "prometheus" and not service:
                skipped.append({"summary": summary, "reason": "未知服务（fixture 数据源仅支持纳管服务）"})
                continue
            message = (
                f"Alertmanager 告警：{summary}（服务 {service or service_raw}）。"
                "请收集该服务的健康指标、异常日志与最近变更，并给出初步排查建议。"
            )
            result = incident_service.run_incident(
                settings,
                provider,
                vector_store,
                message,
                actor="alert-webhook",
                user=None,
                thread_id=f"alert_{uuid.uuid4().hex[:10]}",
                scenario=service or "none",
                force_offline=True,
            )
            accepted.append({"service": result.get("service"), "run_id": result.get("run_id")})
            store.audit(
                settings.db_path,
                "alert-webhook",
                "incident_alert_webhook",
                {"summary": summary, "service": result.get("service"), "run_id": result.get("run_id")},
                "accepted",
            )
        return {"ok": True, "accepted": len(accepted), "skipped": skipped, "runs": accepted}

    @app.post("/api/incident/deployments")
    def incident_deploy_events(request: Request, payload: dict | None = Body(default=None)) -> dict:
        """CI/CD deployment webhook -> deploy_events table (v1.6).

        The missing "recent changes" data source for Prometheus telemetry mode.
        Disabled unless APP_DEPLOY_WEBHOOK_SECRET is set; authenticated via
        X-Deploy-Token / X-Webhook-Token; idempotent by event_id. Accepts a
        single generic/GitLab-deployment payload or ``{"events": [...]}``.
        """
        if not settings.deploy_webhook_secret:
            raise HTTPException(status_code=503, detail="部署事件 webhook 未启用：请设置 APP_DEPLOY_WEBHOOK_SECRET")
        token = request.headers.get("x-deploy-token") or request.headers.get("x-webhook-token") or ""
        if not token or not secrets.compare_digest(token, settings.deploy_webhook_secret):
            store.audit(settings.db_path, "deploy-webhook", "incident_deploy_events", {}, "forbidden")
            raise HTTPException(status_code=401, detail="无效的 webhook 凭据")
        ip = request.client.host if request.client else "unknown"
        allowed, retry_after = limiter.allow(f"deploy-webhook:{ip}", 120)
        if not allowed:
            raise HTTPException(status_code=429, detail="部署事件过于频繁",
                                headers={"Retry-After": str(max(1, int(retry_after) + 1))})
        payload = payload or {}
        raw_events = payload.get("events") if isinstance(payload.get("events"), list) else [payload]
        if not raw_events:
            raise HTTPException(status_code=422, detail="没有可记录的部署事件")
        recorded: list[dict] = []
        duplicates = 0
        skipped: list[dict] = []
        for raw in raw_events[:20]:
            try:
                event = deploy_events.normalize_deploy_payload(raw if isinstance(raw, dict) else {})
                row, created = store.record_deploy_event(settings.db_path, event)
            except ValueError as exc:
                skipped.append({"reason": str(exc)})
                continue
            if created:
                recorded.append({
                    "event_id": row["event_id"],
                    "service": row["service"],
                    "version": row["version"],
                    "occurred_at": row["occurred_at"],
                })
            else:
                duplicates += 1
        if recorded or duplicates:
            store.audit(
                settings.db_path,
                "deploy-webhook",
                "incident_deploy_events",
                {"recorded": len(recorded), "duplicates": duplicates,
                 "services": sorted({item["service"] for item in recorded})},
                "accepted",
            )
        return {"ok": True, "recorded": len(recorded), "duplicates": duplicates,
                "skipped": skipped, "events": recorded}

    # ------------------------------------------------- workflow automation v1.2
    def _visible_run_or_404(run_id: str, user: dict) -> dict:
        run = store.get_workflow_run(settings.db_path, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="流程运行不存在")
        privileged = security.is_anonymous(user) or user.get("role") in {
            "approver", "admin", "legal_reviewer",
        }
        if not privileged and run.get("created_by") != user.get("username"):
            store.audit(settings.db_path, actor_for(user), "workflow_run_view", {"run_id": run_id}, "forbidden")
            raise HTTPException(status_code=403, detail="无权查看他人的流程运行记录")
        return run

    def _workflow_http_error(exc: Exception) -> HTTPException:
        if isinstance(exc, WorkflowNotFound):
            return HTTPException(status_code=404, detail=str(exc))
        if isinstance(exc, WorkflowStateError):
            return HTTPException(status_code=409, detail=str(exc))
        if isinstance(exc, PermissionError):
            return HTTPException(status_code=403, detail=str(exc))
        return HTTPException(status_code=422, detail=str(exc))

    @app.get("/api/workflows")
    def list_workflows(user: dict = Depends(current_user)) -> dict:
        try:
            workflows = workflow_service.list_workflows(settings)
        except WorkflowError as exc:
            raise HTTPException(status_code=500, detail=f"工作流定义加载失败: {exc}") from exc
        return {"workflows": workflows, "gate_roles_default": ["legal_reviewer", "approver", "admin"]}

    @app.get("/api/workflows/{workflow_id}")
    def get_workflow(workflow_id: str, user: dict = Depends(current_user)) -> dict:
        try:
            return {"workflow": workflow_service.get_workflow(settings, workflow_id)}
        except WorkflowError as exc:
            raise _workflow_http_error(exc) from exc

    @app.post("/api/workflows/{workflow_id}/runs")
    def start_workflow_run(
        workflow_id: str,
        payload: WorkflowRunRequest,
        request: Request,
        user: dict = Depends(current_user),
    ) -> dict:
        enforce_rate(request, user)
        actor = actor_for(user)
        inputs = dict(payload.inputs or {})
        title = payload.title
        if inputs.get("contract_id"):
            contract = _visible_contract_or_404(str(inputs["contract_id"]).strip(), user)
            if workflow_id == "contract_review" and not title:
                title = f"合同审查：{contract['filename']}"
        if workflow_id == "contract_review" and not str(inputs.get("contract_id") or "").strip():
            raise HTTPException(status_code=422, detail="缺少必填输入: contract_id")
        try:
            return workflow_service.start_run(
                settings,
                workflow_id,
                inputs,
                actor=actor,
                title=title,
                idempotency_key=payload.idempotency_key,
                background=True,
            )
        except (WorkflowError, PermissionError) as exc:
            raise _workflow_http_error(exc) from exc

    @app.get("/api/workflow-runs")
    def list_workflow_runs(
        limit: int = Query(default=30, ge=1, le=100),
        workflow_id: str | None = Query(default=None),
        status: str | None = Query(default=None),
        user: dict = Depends(current_user),
    ) -> dict:
        try:
            runs = workflow_service.list_runs(
                settings, limit=limit, workflow_id=workflow_id, status=status, user=user
            )
        except WorkflowError as exc:
            raise _workflow_http_error(exc) from exc
        return {"runs": runs}

    @app.get("/api/workflow-runs/{run_id}")
    def get_workflow_run(run_id: str, user: dict = Depends(current_user)) -> dict:
        _visible_run_or_404(run_id, user)
        try:
            return workflow_service.get_run_detail(settings, run_id)
        except WorkflowError as exc:
            raise _workflow_http_error(exc) from exc

    @app.post("/api/workflow-runs/{run_id}/decision")
    def decide_workflow_run(
        run_id: str,
        payload: WorkflowDecisionRequest,
        request: Request,
        user: dict = Depends(current_user),
    ) -> dict:
        enforce_rate(request, user)
        _visible_run_or_404(run_id, user)
        actor = actor_for(user)
        try:
            return workflow_service.decide_run(
                settings,
                run_id,
                approved=payload.approved,
                actor=actor,
                note=payload.note,
                node_id=payload.node_id,
                user=user,
                background=True,
            )
        except PermissionError as exc:
            store.audit(
                settings.db_path,
                actor,
                "workflow_gate_decision",
                {"run_id": run_id, "approved": bool(payload.approved)},
                "forbidden",
            )
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except WorkflowError as exc:
            raise _workflow_http_error(exc) from exc

    @app.post("/api/workflow-runs/{run_id}/cancel")
    def cancel_workflow_run(run_id: str, user: dict = Depends(current_user)) -> dict:
        _visible_run_or_404(run_id, user)
        try:
            return workflow_service.cancel_run(
                settings, run_id, actor=actor_for(user), user=user
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except WorkflowError as exc:
            raise _workflow_http_error(exc) from exc

    return app


app = create_app()
