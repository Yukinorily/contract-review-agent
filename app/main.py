"""FastAPI entrypoint for the enterprise knowledge assistant MVP (v0.2)."""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import observability, store
from .agent_service import run_agent
from .config import Settings
from .embeddings import EmbeddingError, build_embedding_provider
from .index import ensure_index, index_status, make_vector_store
from .ingest import ingest_bytes
from .query_service import run_query
from .vector_store import VectorStoreError

STATIC_DIR = Path(__file__).resolve().parent / "static"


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


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    store.init_db(settings.db_path)
    store.seed_demo_tickets(settings.db_path)
    provider = build_embedding_provider(settings)
    vector_store = make_vector_store(settings, provider)
    index_info = ensure_index(settings, provider, vector_store)

    app = FastAPI(
        title="企业知识库助手 MVP",
        description="RAG 知识库 + LangGraph Agent MVP v0.4.1：Qdrant 向量 + BM25、工具调用与人工确认、请求日志/反馈/成本估算、评测门禁。",
        version="0.4.1",
    )
    app.state.settings = settings
    app.state.provider = provider
    app.state.vector_store = vector_store
    app.state.index_info = index_info

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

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
            "version": "0.4.1",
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
            "agent": {
                "framework": "langgraph",
                "llm_enabled": settings.llm_enabled,
                "tools": ["search_knowledge", "get_ticket", "create_ticket"],
                "write_requires_confirmation": True,
                "max_steps": settings.agent_max_steps,
                "max_tool_calls": settings.agent_max_tool_calls,
                "pending_ttl_seconds": settings.pending_ttl_seconds,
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
            "retrieval": "hybrid_rrf(bm25 + qdrant cosine)",
            "corpus": store.corpus_stats(settings.db_path),
            "chunk_size": settings.chunk_size,
            "chunk_overlap": settings.chunk_overlap,
        }

    @app.get("/api/documents")
    def list_documents() -> dict:
        return {"documents": store.list_documents(settings.db_path)}

    @app.post("/api/documents")
    def upload_documents(files: list[UploadFile] = File(...)) -> dict:
        results: list[dict] = []
        for upload in files:
            filename = upload.filename or "unnamed"
            try:
                data = upload.file.read()
                outcome = ingest_bytes(
                    settings,
                    filename,
                    data,
                    provider=provider,
                    vector_store=vector_store,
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
        return {"results": results, "documents": store.list_documents(settings.db_path)}

    @app.delete("/api/documents/{doc_id}")
    def delete_document(doc_id: str) -> dict:
        if store.get_document(settings.db_path, doc_id) is None:
            raise HTTPException(status_code=404, detail="文档不存在")
        try:
            vector_store.delete_document(doc_id)
        except VectorStoreError as exc:
            raise HTTPException(status_code=503, detail=f"向量库删除失败：{exc}") from exc
        if not store.delete_document(settings.db_path, doc_id):
            raise HTTPException(status_code=404, detail="文档不存在")
        return {"deleted": True, "id": doc_id}

    @app.post("/api/query")
    def query(payload: QueryRequest) -> dict:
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
        )

    @app.get("/api/logs")
    def list_logs(limit: int = 20) -> dict:
        return {"logs": observability.recent_logs(settings, max(1, min(limit, 200)))}

    @app.get("/api/stats")
    def get_stats() -> dict:
        return observability.stats(settings)

    @app.post("/api/logs/{log_id}/feedback")
    def submit_feedback(log_id: str, payload: FeedbackRequest) -> dict:
        updated = store.add_query_feedback(settings.db_path, log_id, payload.helpful, payload.comment)
        if not updated:
            raise HTTPException(status_code=404, detail="请求日志不存在")
        store.audit(
            settings.db_path,
            (payload.actor or "demo-user").strip()[:60] or "demo-user",
            "query_feedback",
            {"log_id": log_id, "helpful": payload.helpful},
            "up" if payload.helpful else "down",
        )
        return {
            "ok": True,
            "id": log_id,
            "feedback": "up" if payload.helpful else "down",
        }

    @app.post("/api/agent/chat")
    def agent_chat(payload: AgentChatRequest) -> dict:
        message = payload.message.strip()
        if not message:
            raise HTTPException(status_code=422, detail="消息不能为空")
        return run_agent(
            settings,
            provider,
            vector_store,
            message,
            actor=payload.actor or "demo-user",
        )

    @app.post("/api/agent/confirm")
    def agent_confirm(payload: ConfirmRequest) -> dict:
        outcome = store.confirm_action(
            settings.db_path, payload.confirmation_id, payload.approve, payload.actor
        )
        status = outcome.get("status")
        if status == "not_found":
            raise HTTPException(status_code=404, detail="确认单不存在")
        if status == "unsupported_tool":
            raise HTTPException(status_code=422, detail="不支持确认该类型的工具")
        outcome["message"] = CONFIRM_MESSAGES.get(status, status)
        return outcome

    @app.get("/api/tickets")
    def list_tickets(limit: int = 50) -> dict:
        return {"tickets": store.list_tickets(settings.db_path, max(1, min(limit, 200)))}

    @app.get("/api/audit")
    def list_audit(limit: int = 50) -> dict:
        return {"audit": store.list_audit(settings.db_path, max(1, min(limit, 200)))}

    return app


app = create_app()
