"""Answer generation: OpenAI-compatible LLM when configured, else offline extractive mode."""
from __future__ import annotations

import json
import re

import httpx

from . import tracing
from .config import Settings
from .prompts import RAG_SYSTEM_PROMPT


def _location(hit: dict) -> str:
    parts = [str(hit.get("filename") or "未知文档")]
    if hit.get("page"):
        parts.append(f"第{hit['page']}页")
    location = hit.get("section_path") or hit.get("section")
    if location:
        parts.append(str(location))
    if hit.get("source_note"):
        parts.append(str(hit["source_note"]))
    return " / ".join(parts)


def build_context(hits: list[dict], settings: Settings | None = None) -> str:
    """Assemble the knowledge-base context.

    v1.5 small-to-big: when a hit carries ``parent_content`` the generation stage
    reads the larger parent chunk while citations keep pointing at the precise
    child. Blocks are deduplicated by parent, capped by
    ``settings.context_max_chars``, and wrapped with Spotlighting markers.
    """
    from . import spotlight

    blocks: list[dict] = []
    used_parents: set[int] = set()
    used_children: set[int] = set()
    budget = settings.context_max_chars if settings else 12000
    used_chars = 0
    for hit in hits:
        parent_id = hit.get("parent_id")
        parent_content = hit.get("parent_content")
        use_parent = (
            settings is not None
            and settings.parent_retrieval
            and parent_id
            and parent_id not in used_parents
            and parent_content
        )
        if use_parent:
            used_parents.add(parent_id)
        elif hit["id"] in used_children:
            continue  # same child already included via its parent or an earlier hit
        else:
            used_children.add(hit["id"])
        content = parent_content if use_parent else hit["content"]
        block_chars = len(content)
        if blocks and used_chars + block_chars > budget:
            continue  # budget exhausted; earlier blocks stay
        used_chars += block_chars
        block = dict(hit)
        block["content"] = content
        if use_parent:
            block["source_note"] = "父级上下文"
        blocks.append(block)
    return spotlight.wrap_documents(blocks, settings)


def _call_llm(settings: Settings, question: str, hits: list[dict]) -> tuple[str, dict]:
    messages = [
        {"role": "system", "content": RAG_SYSTEM_PROMPT},
        {"role": "user", "content": f"资料：\n{build_context(hits, settings)}\n\n问题：{question}"},
    ]
    with tracing.span(
        settings,
        "gen_ai.chat",
        {
            "gen_ai.system": "openai_compatible",
            "gen_ai.request.model": settings.llm_model,
            "gen_ai.operation.name": "chat_completions",
            "app.llm.stream": False,
        },
    ) as otel_span:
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
    if otel_span is not None:
        otel_span.set_attribute("gen_ai.usage.input_tokens", tokens["input_tokens"])
        otel_span.set_attribute("gen_ai.usage.output_tokens", tokens["output_tokens"])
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
    lines.append("配置 APP_LLM_API_KEY（以及 APP_LLM_BASE_URL / APP_LLM_MODEL）后，将基于以上资料生成归纳回答。")
    return "\n".join(lines)


def extractive_answer(hits: list[dict]) -> str:
    """Offline extractive answer (also used when LLM is disabled or budget-blocked)."""
    return _extractive_answer(hits)


def _rag_messages(question: str, hits: list[dict]) -> list[dict]:
    return [
        {"role": "system", "content": RAG_SYSTEM_PROMPT},
        {"role": "user", "content": f"资料：\n{build_context(hits, settings)}\n\n问题：{question}"},
    ]


def stream_llm(question: str, hits: list[dict], settings: Settings):
    """Yield ``{"type": "delta", "text": ...}`` events then one ``{"type": "done", ...}``.

    Falls back to the offline extractive answer when the provider is not
    configured or the streaming call fails before producing content.
    """
    if not settings.llm_enabled:
        yield {
            "type": "done",
            "answer": _extractive_answer(hits),
            "mode": "offline_extractive",
            "model": None,
            "warning": None,
            "input_tokens": 0,
            "output_tokens": 0,
        }
        return

    messages = _rag_messages(question, hits)
    payload = {
        "model": settings.llm_model,
        "messages": messages,
        "temperature": 0.1,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    chunks: list[str] = []
    input_tokens = 0
    output_tokens = 0
    error: str | None = None
    try:
        with httpx.stream(
            "POST",
            f"{settings.llm_base_url}/chat/completions",
            headers={
                "Authorization": f"Bearer {settings.llm_api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=settings.llm_timeout,
        ) as response:
            if response.status_code >= 400:
                detail = response.read().decode("utf-8", "replace")[:200].replace("\n", " ")
                raise RuntimeError(f"LLM 返回 {response.status_code}：{detail}")
            for raw_line in response.iter_lines():
                line = raw_line.decode("utf-8", "replace") if isinstance(raw_line, bytes) else raw_line
                line = line.strip()
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    item = json.loads(data)
                except ValueError:
                    continue
                usage = item.get("usage") or {}
                if usage:
                    input_tokens = int(usage.get("prompt_tokens") or usage.get("input_tokens") or input_tokens)
                    output_tokens = int(
                        usage.get("completion_tokens") or usage.get("output_tokens") or output_tokens
                    )
                choices = item.get("choices") or []
                if choices:
                    delta = choices[0].get("delta") or {}
                    text = delta.get("content")
                    if isinstance(text, str) and text:
                        chunks.append(text)
                        yield {"type": "delta", "text": text}
    except Exception as exc:  # noqa: BLE001 - degrade gracefully
        error = f"{type(exc).__name__}: {str(exc)[:160]}"

    answer = "".join(chunks).strip()
    if not answer:
        yield {
            "type": "done",
            "answer": _extractive_answer(hits),
            "mode": "offline_extractive",
            "model": None,
            "warning": f"LLM 流式调用失败，已切换为离线片段模式：{error or '空响应'}",
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
        return
    if error:
        yield {
            "type": "done",
            "answer": answer,
            "mode": "llm_partial",
            "model": settings.llm_model,
            "warning": f"LLM 流式输出中断：{error}",
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
        return
    yield {
        "type": "done",
        "answer": answer,
        "mode": "llm",
        "model": settings.llm_model,
        "warning": None,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }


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
