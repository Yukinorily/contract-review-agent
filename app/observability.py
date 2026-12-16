"""Lightweight observability: query logs, token/cost accounting, feedback stats.

This is a local, SQLite-backed substitute for a full tracing backend. It records
one row per RAG or Agent request with latency breakdown, tokens, estimated cost,
prompt version, warnings and user feedback so regressions can be inspected
without external infrastructure.
"""
from __future__ import annotations

from . import store
from .config import Settings
from .prompts import PROMPT_VERSION


def active_prompt_version(settings: Settings) -> str:
    return (settings.prompt_version_override or PROMPT_VERSION).strip()


def estimate_cost(settings: Settings, input_tokens: int, output_tokens: int) -> float:
    """Estimated request cost from configurable per-1M-token prices (0 = not priced)."""
    cost = (
        int(input_tokens or 0) / 1_000_000 * settings.llm_price_input_per_1m
        + int(output_tokens or 0) / 1_000_000 * settings.llm_price_output_per_1m
    )
    return round(cost, 6)


def record_query(
    settings: Settings,
    *,
    kind: str,
    actor: str,
    question: str,
    mode: str | None,
    status: str | None,
    model: str | None = None,
    embedding_model: str | None = None,
    latency_ms: float = 0.0,
    retrieval_ms: float | None = None,
    generation_ms: float | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    steps: int = 0,
    tool_calls: int = 0,
    citations_count: int = 0,
    warning: str | None = None,
    meta: dict | None = None,
) -> dict:
    prompt_version = active_prompt_version(settings)
    cost = estimate_cost(settings, input_tokens, output_tokens)
    log_id = store.insert_query_log(
        settings.db_path,
        {
            "kind": kind,
            "actor": actor,
            "prompt_version": prompt_version,
            "question": question,
            "mode": mode,
            "status": status,
            "model": model,
            "embedding_model": embedding_model,
            "latency_ms": latency_ms,
            "retrieval_ms": retrieval_ms,
            "generation_ms": generation_ms,
            "input_tokens": int(input_tokens or 0),
            "output_tokens": int(output_tokens or 0),
            "cost": cost,
            "currency": settings.cost_currency,
            "steps": steps,
            "tool_calls": tool_calls,
            "citations_count": citations_count,
            "warning": warning,
            "meta": meta or {},
        },
    )
    return {
        "log_id": log_id,
        "prompt_version": prompt_version,
        "input_tokens": int(input_tokens or 0),
        "output_tokens": int(output_tokens or 0),
        "cost": cost,
        "currency": settings.cost_currency,
    }


def recent_logs(settings: Settings, limit: int = 20) -> list[dict]:
    return store.list_query_logs(settings.db_path, limit)


def stats(settings: Settings) -> dict:
    result = store.query_stats(settings.db_path)
    result["currency"] = settings.cost_currency
    result["pricing_configured"] = bool(
        settings.llm_price_input_per_1m > 0 or settings.llm_price_output_per_1m > 0
    )
    result["prompt_version"] = active_prompt_version(settings)
    return result
