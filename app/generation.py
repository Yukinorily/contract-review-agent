"""Answer generation: OpenAI-compatible LLM when configured, else offline extractive mode."""
from __future__ import annotations

import re

import httpx

from .config import Settings
from .prompts import RAG_SYSTEM_PROMPT


def _location(hit: dict) -> str:
    parts = [str(hit.get("filename") or "未知文档")]
    if hit.get("page"):
        parts.append(f"第{hit['page']}页")
    if hit.get("section"):
        parts.append(str(hit["section"]))
    return " / ".join(parts)


def build_context(hits: list[dict]) -> str:
    return "\n\n".join(
        f"[{number}] 来源：{_location(hit)}\n{hit['content']}" for number, hit in enumerate(hits, start=1)
    )


def _call_llm(settings: Settings, question: str, hits: list[dict]) -> tuple[str, dict]:
    messages = [
        {"role": "system", "content": RAG_SYSTEM_PROMPT},
        {"role": "user", "content": f"资料：\n{build_context(hits)}\n\n问题：{question}"},
    ]
    response = httpx.post(
        f"{settings.llm_base_url}/chat/completions",
        headers={
            "Authorization": f"Bearer {settings.llm_api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": settings.llm_model,
            "messages": messages,
            "temperature": 0.1,
        },
        timeout=settings.llm_timeout,
    )
    response.raise_for_status()
    payload = response.json()
    content = payload["choices"][0]["message"]["content"]
    if not isinstance(content, str) or not content.strip():
        raise ValueError("LLM 返回了空内容")
    usage = payload.get("usage") or {}
    tokens = {
        "input_tokens": int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or usage.get("output_tokens") or 0),
    }
    return content.strip(), tokens


def _extractive_answer(hits: list[dict]) -> str:
    lines = [
        "当前为离线演示模式（未配置 LLM）。下面是从知识库中检索到的原文片段，供你核对：",
        "",
    ]
    for number, hit in enumerate(hits[:2], start=1):
        snippet = re.sub(r"\s+", " ", hit["content"]).strip()
        clipped = snippet[:260] + ("…" if len(snippet) > 260 else "")
        lines.append(f"[{number}] {clipped}")
    lines.append("")
    lines.append("配置 MVP_LLM_API_KEY（以及 MVP_LLM_BASE_URL / MVP_LLM_MODEL）后，将基于以上资料生成归纳回答。")
    return "\n".join(lines)


def generate_answer(question: str, hits: list[dict], settings: Settings) -> dict:
    warning: str | None = None
    if settings.llm_enabled:
        try:
            answer, tokens = _call_llm(settings, question, hits)
            return {
                "answer": answer,
                "mode": "llm",
                "model": settings.llm_model,
                "warning": None,
                "input_tokens": tokens["input_tokens"],
                "output_tokens": tokens["output_tokens"],
            }
        except Exception as exc:  # noqa: BLE001 - degrade gracefully to offline mode
            warning = f"LLM 调用失败，已切换为离线片段模式：{type(exc).__name__}: {str(exc)[:160]}"

    return {
        "answer": _extractive_answer(hits),
        "mode": "offline_extractive",
        "model": None,
        "warning": warning,
        "input_tokens": 0,
        "output_tokens": 0,
    }
