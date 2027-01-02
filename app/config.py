"""Application configuration loaded from environment variables (and optional .env)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Tiny .env loader so the platform needs no extra dependency."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_optional_float(name: str) -> float | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_optional_int(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


@dataclass(frozen=True)
class Settings:
    # storage
    db_path: Path
    qdrant_path: Path = APP_DIR / "data" / "qdrant"
    qdrant_url: str = ""
    qdrant_api_key: str = ""
    qdrant_collection: str = "knowledge_chunks"
    # chunking / upload
    chunk_size: int = 450
    chunk_overlap: int = 60
    default_top_k: int = 5
    max_top_k: int = 10
    max_upload_mb: int = 10
    # generation (OpenAI-compatible chat completions)
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_timeout: float = 45.0
    # embeddings
    embedding_provider: str = "auto"  # auto | local_hash | openai_compatible
    embedding_base_url: str = "https://api.openai.com/v1"
    embedding_api_key: str = ""
    embedding_model: str = "text-embedding-3-small"
    embedding_dimensions: int | None = None
    embedding_timeout: float = 30.0
    embedding_batch_size: int = 32
    hash_dim: int = 4096
    # retrieval
    vector_score_threshold: float | None = None
    bm25_score_threshold: float = 0.0
    qdrant_candidate_k: int = 20
    # rerank (v1.4/v1.5): auto = DashScope -> TEI -> local ONNX -> RRF 的降级链
    rerank_provider: str = "auto"  # auto | none | dashscope | tei | local
    rerank_model: str = "gte-rerank-v2"
    rerank_api_key: str = ""
    rerank_base_url: str = "https://dashscope.aliyuncs.com"
    rerank_candidate_k: int = 20
    rerank_timeout: float = 10.0
    # local ONNX cross-encoder（可选依赖 onnxruntime + tokenizers；模型 544MB INT8）
    rerank_tei_url: str = ""
    rerank_local_model_path: Path | None = None
    rerank_local_max_docs: int = 10
    # telemetry adapters (v1.5, HolmesGPT-style read-only data-source layer)
    telemetry_provider: str = "fixture"  # fixture | prometheus
    prometheus_url: str = ""
    loki_url: str = ""
    telemetry_token: str = ""
    telemetry_timeout: float = 8.0
    prometheus_service_label: str = "service"
    loki_service_label: str = "service"
    # alertmanager webhook (P1-4): empty secret = endpoint disabled
    alert_webhook_secret: str = ""
    # deploy-events webhook (v1.6): empty secret = endpoint disabled
    deploy_webhook_secret: str = ""
    # parent-child retrieval（v1.5 P1-2，参考 LangChain ParentDocumentRetriever 的 small-to-big）
    parent_retrieval: bool = True
    parent_chunk_size: int = 1400
    parent_overlap: int = 100
    context_max_chars: int = 12000
    # spotlighting (v1.5): delimit + datamark untrusted retrieved/tool content (P1-3)
    spotlighting: bool = True
    # tracing (v1.4 P1-5): OTel spans with gen_ai.* semantic conventions (default off)
    otel_enabled: bool = False
    otel_exporter: str = "none"  # none | console | otlp
    otel_service_name: str = "contract-review-agent"
    otel_endpoint: str = ""      # e.g. https://langfuse.example.com/api/public/otel
    otel_headers: str = ""       # "Authorization=Bearer sk-lf-...,langfuse-project-id=..."
    # agent / workflow
    agent_max_steps: int = 6
    agent_max_tool_calls: int = 8
    pending_ttl_seconds: int = 600
    # contract review (v0.6; v1.0 adds verification / PII redaction / async jobs)
    contract_max_chars: int = 24000
    contract_verify_llm: bool = True
    contract_pii_redaction: bool = True
    contract_json_retries: int = 1
    # incident copilot (v1.1)
    incident_tool_max_chars: int = 2600
    incident_json_retries: int = 1
    incident_default_scenario: str = "none"
    # observability / cost accounting (prices are per 1M tokens; 0 = not priced)
    llm_price_input_per_1m: float = 0.0
    llm_price_output_per_1m: float = 0.0
    cost_currency: str = "CNY"
    prompt_version_override: str = ""
    # security / governance (v0.5; v1.3 P0-4 baseline)
    auth_required: bool = True
    seed_demo_users: bool = False  # P0-4: demo accounts are opt-in, never on by default
    admin_bootstrap_username: str = ""
    admin_bootstrap_password: str = ""
    session_ttl_seconds: int = 28800
    rate_limit_per_minute: int = 120
    daily_request_limit: int = 0
    daily_cost_limit: float = 0.0
    login_max_failures: int = 5
    login_lockout_seconds: int = 900
    session_cookie_name: str = "app_session"
    csrf_cookie_name: str = "app_csrf"
    cookie_secure: bool = False
    audit_retention_days: int = 180
    query_log_retention_days: int = 90
    # persistence / background jobs (v1.3 P0-1/P0-3)
    job_poll_interval: float = 0.25
    job_lease_seconds: int = 60
    job_max_attempts: int = 3
    checkpoint_db_path: Path | None = None
    checkpoint_retention_days: int = 30
    checkpoint_keep_latest: int = 50

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_api_key.strip())

    @property
    def resolved_checkpoint_db_path(self) -> Path:
        """Checkpoint store next to the main DB unless explicitly configured."""
        if self.checkpoint_db_path:
            return Path(self.checkpoint_db_path)
        return Path(self.db_path).with_name((Path(self.db_path).stem or "app") + "_checkpoints.db")

    @property
    def qdrant_mode(self) -> str:
        return "remote" if self.qdrant_url else "local"

    def resolved_embedding_provider(self) -> str:
        choice = (self.embedding_provider or "auto").strip().lower()
        if choice == "auto":
            return "openai_compatible" if self.embedding_api_key.strip() else "local_hash"
        return choice

    @classmethod
    def from_env(cls, env_file: Path | None = None) -> "Settings":
        _load_dotenv(env_file or (APP_DIR / ".env"))
        db_value = os.getenv("APP_DB_PATH") or str(APP_DIR / "data" / "app.db")
        qdrant_value = os.getenv("APP_QDRANT_PATH") or str(APP_DIR / "data" / "qdrant")
        llm_base_url = os.getenv("APP_LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        llm_api_key = os.getenv("APP_LLM_API_KEY", "")
        embedding_api_key = os.getenv("APP_EMBEDDING_API_KEY", "") or llm_api_key
        embedding_base_url = (os.getenv("APP_EMBEDDING_BASE_URL") or llm_base_url).rstrip("/")
        dimensions_value = _env_optional_int("APP_EMBEDDING_DIMENSIONS")
        return cls(
            db_path=Path(db_value),
            qdrant_path=Path(qdrant_value),
            qdrant_url=os.getenv("APP_QDRANT_URL", "").strip().rstrip("/"),
            qdrant_api_key=os.getenv("APP_QDRANT_API_KEY", ""),
            qdrant_collection=os.getenv("APP_QDRANT_COLLECTION", "knowledge_chunks").strip()
            or "knowledge_chunks",
            chunk_size=max(100, _env_int("APP_CHUNK_SIZE", 450)),
            chunk_overlap=max(0, _env_int("APP_CHUNK_OVERLAP", 60)),
            default_top_k=min(10, max(1, _env_int("APP_TOP_K", 5))),
            max_top_k=10,
            max_upload_mb=max(1, _env_int("APP_MAX_UPLOAD_MB", 10)),
            llm_base_url=llm_base_url,
            llm_api_key=llm_api_key,
            llm_model=os.getenv("APP_LLM_MODEL", "gpt-4o-mini"),
            llm_timeout=max(5.0, _env_float("APP_LLM_TIMEOUT", 45.0)),
            embedding_provider=os.getenv("APP_EMBEDDING_PROVIDER", "auto").strip().lower() or "auto",
            embedding_base_url=embedding_base_url,
            embedding_api_key=embedding_api_key,
            embedding_model=os.getenv("APP_EMBEDDING_MODEL", "text-embedding-3-small").strip()
            or "text-embedding-3-small",
            embedding_dimensions=dimensions_value if dimensions_value and dimensions_value > 0 else None,
            embedding_timeout=max(5.0, _env_float("APP_EMBEDDING_TIMEOUT", 30.0)),
            embedding_batch_size=max(1, _env_int("APP_EMBEDDING_BATCH_SIZE", 32)),
            hash_dim=max(64, _env_int("APP_HASH_DIM", 4096)),
            vector_score_threshold=_env_optional_float("APP_VECTOR_SCORE_THRESHOLD"),
            bm25_score_threshold=max(0.0, _env_float("APP_BM25_SCORE_THRESHOLD", 0.0)),
            qdrant_candidate_k=max(5, _env_int("APP_QDRANT_CANDIDATE_K", 20)),
            rerank_provider=os.getenv("APP_RERANK_PROVIDER", "auto").strip().lower() or "auto",
            rerank_model=os.getenv("APP_RERANK_MODEL", "gte-rerank-v2").strip() or "gte-rerank-v2",
            rerank_api_key=os.getenv("APP_RERANK_API_KEY", "") or llm_api_key,
            rerank_base_url=os.getenv("APP_RERANK_BASE_URL", "https://dashscope.aliyuncs.com").strip().rstrip("/")
            or "https://dashscope.aliyuncs.com",
            rerank_candidate_k=max(5, _env_int("APP_RERANK_CANDIDATE_K", 20)),
            rerank_timeout=max(2.0, _env_float("APP_RERANK_TIMEOUT", 10.0)),
            rerank_tei_url=os.getenv("APP_RERANK_TEI_URL", "").strip().rstrip("/"),
            rerank_local_model_path=Path(os.getenv("APP_RERANK_LOCAL_MODEL_PATH"))
            if os.getenv("APP_RERANK_LOCAL_MODEL_PATH", "").strip()
            else (APP_DIR / "data" / "models" / "bge-reranker-v2-m3-int8.onnx"),
            rerank_local_max_docs=max(3, _env_int("APP_RERANK_LOCAL_MAX_DOCS", 10)),
            telemetry_provider=os.getenv("APP_TELEMETRY_PROVIDER", "fixture").strip().lower() or "fixture",
            prometheus_url=os.getenv("APP_PROMETHEUS_URL", "").strip().rstrip("/"),
            loki_url=os.getenv("APP_LOKI_URL", "").strip().rstrip("/"),
            telemetry_token=os.getenv("APP_TELEMETRY_TOKEN", ""),
            telemetry_timeout=max(2.0, _env_float("APP_TELEMETRY_TIMEOUT", 8.0)),
            prometheus_service_label=os.getenv("APP_PROMETHEUS_SERVICE_LABEL", "service").strip() or "service",
            loki_service_label=os.getenv("APP_LOKI_SERVICE_LABEL", "service").strip() or "service",
            alert_webhook_secret=os.getenv("APP_ALERT_WEBHOOK_SECRET", ""),
            deploy_webhook_secret=os.getenv("APP_DEPLOY_WEBHOOK_SECRET", ""),
            parent_retrieval=_env_bool("APP_PARENT_RETRIEVAL", True),
            parent_chunk_size=max(600, _env_int("APP_PARENT_CHUNK_SIZE", 1400)),
            parent_overlap=max(0, _env_int("APP_PARENT_OVERLAP", 100)),
            context_max_chars=max(3000, _env_int("APP_CONTEXT_MAX_CHARS", 12000)),
            spotlighting=_env_bool("APP_SPOTLIGHTING", True),
            otel_enabled=_env_bool("APP_OTEL_ENABLED", False),
            otel_exporter=os.getenv("APP_OTEL_EXPORTER", "none").strip().lower() or "none",
            otel_service_name=os.getenv("APP_OTEL_SERVICE_NAME", "contract-review-agent").strip()
            or "contract-review-agent",
            otel_endpoint=os.getenv("APP_OTEL_ENDPOINT", "").strip().rstrip("/"),
            otel_headers=os.getenv("APP_OTEL_HEADERS", "").strip(),
            agent_max_steps=max(1, min(12, _env_int("APP_AGENT_MAX_STEPS", 6))),
            agent_max_tool_calls=max(1, min(20, _env_int("APP_AGENT_MAX_TOOL_CALLS", 8))),
            pending_ttl_seconds=max(30, _env_int("APP_PENDING_TTL_SECONDS", 600)),
            contract_max_chars=max(2000, _env_int("APP_CONTRACT_MAX_CHARS", 24000)),
            contract_verify_llm=_env_bool("APP_CONTRACT_VERIFY_LLM", True),
            contract_pii_redaction=_env_bool("APP_CONTRACT_PII_REDACTION", True),
            contract_json_retries=max(0, min(3, _env_int("APP_CONTRACT_JSON_RETRIES", 1))),
            incident_tool_max_chars=max(600, min(8000, _env_int("APP_INCIDENT_TOOL_MAX_CHARS", 2600))),
            incident_json_retries=max(0, min(3, _env_int("APP_INCIDENT_JSON_RETRIES", 1))),
            incident_default_scenario=(os.getenv("APP_INCIDENT_DEFAULT_SCENARIO", "none").strip().lower() or "none"),
            llm_price_input_per_1m=max(0.0, _env_float("APP_LLM_PRICE_INPUT_PER_1M", 0.0)),
            llm_price_output_per_1m=max(0.0, _env_float("APP_LLM_PRICE_OUTPUT_PER_1M", 0.0)),
            cost_currency=os.getenv("APP_COST_CURRENCY", "CNY").strip() or "CNY",
            prompt_version_override=os.getenv("APP_PROMPT_VERSION", "").strip(),
            auth_required=_env_bool("APP_AUTH_REQUIRED", True),
            seed_demo_users=_env_bool("APP_SEED_DEMO_USERS", False),
            admin_bootstrap_username=os.getenv("APP_ADMIN_USERNAME", "").strip().lower(),
            admin_bootstrap_password=os.getenv("APP_ADMIN_PASSWORD", ""),
            session_ttl_seconds=max(300, _env_int("APP_SESSION_TTL_SECONDS", 28800)),
            rate_limit_per_minute=max(0, _env_int("APP_RATE_LIMIT_PER_MINUTE", 120)),
            daily_request_limit=max(0, _env_int("APP_DAILY_REQUEST_LIMIT", 0)),
            daily_cost_limit=max(0.0, _env_float("APP_DAILY_COST_LIMIT", 0.0)),
            login_max_failures=max(3, min(20, _env_int("APP_LOGIN_MAX_FAILURES", 5))),
            login_lockout_seconds=max(30, _env_int("APP_LOGIN_LOCKOUT_SECONDS", 900)),
            session_cookie_name=os.getenv("APP_SESSION_COOKIE", "app_session").strip() or "app_session",
            csrf_cookie_name=os.getenv("APP_CSRF_COOKIE", "app_csrf").strip() or "app_csrf",
            cookie_secure=_env_bool("APP_COOKIE_SECURE", False),
            audit_retention_days=max(180, _env_int("APP_AUDIT_RETENTION_DAYS", 180)),
            query_log_retention_days=max(30, _env_int("APP_QUERY_LOG_RETENTION_DAYS", 90)),
            job_poll_interval=max(0.05, _env_float("APP_JOB_POLL_INTERVAL", 0.25)),
            job_lease_seconds=max(5, _env_int("APP_JOB_LEASE_SECONDS", 60)),
            job_max_attempts=max(1, min(10, _env_int("APP_JOB_MAX_ATTEMPTS", 3))),
            checkpoint_db_path=Path(os.getenv("APP_CHECKPOINT_DB_PATH")) if os.getenv("APP_CHECKPOINT_DB_PATH", "").strip() else None,
            checkpoint_retention_days=max(1, _env_int("APP_CHECKPOINT_RETENTION_DAYS", 30)),
            checkpoint_keep_latest=max(2, _env_int("APP_CHECKPOINT_KEEP_LATEST", 50)),
        )
