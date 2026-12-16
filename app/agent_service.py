"""LangGraph Agent (v0.4): tool calling with human confirmation for write actions.

Tools:
- search_knowledge(query)         read  -> existing hybrid RAG retrieval (BM25 + Qdrant)
- get_ticket(ticket_id)           read  -> SQLite tickets table (demo data)
- create_ticket(title, desc, ...) write -> never executed directly; creates a pending
                                            action that must be confirmed via
                                            POST /api/agent/confirm

The graph is stateless per request: START -> agent -> (tools -> agent)* -> END.
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any, Callable, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph

from . import observability, store
from .config import Settings
from .embeddings import EmbeddingProvider
from .prompts import AGENT_SYSTEM_PROMPT as SYSTEM_PROMPT
from .query_service import retrieve, run_query
from .vector_store import QdrantVectorStore

TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "search_knowledge",
            "description": "检索企业内部知识库（年假制度、VPN 与权限、生产变更与故障响应、客户数据保留、AI 使用规范等），返回带编号的资料片段。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "检索问题或关键词"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_ticket",
            "description": "按工单号查询工单详情，例如 INC-1001。",
            "parameters": {
                "type": "object",
                "properties": {
                    "ticket_id": {"type": "string", "description": "工单号，例如 INC-1001"},
                },
                "required": ["ticket_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_ticket",
            "description": "创建新工单（写操作）。调用后系统会暂停并等待用户人工确认，确认前不会真正写入。",
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "工单标题，简洁明确"},
                    "description": {"type": "string", "description": "问题描述、影响范围和已尝试步骤"},
                    "priority": {
                        "type": "string",
                        "enum": ["P1", "P2", "P3"],
                        "description": "优先级：P1 核心业务不可用，P2 部分受影响，P3 咨询或低影响",
                    },
                },
                "required": ["title", "description"],
                "additionalProperties": False,
            },
        },
    },
]

ChatFn = Callable[[list[dict]], dict]


class AgentState(TypedDict, total=False):
    messages: list[dict]
    steps: int
    tool_calls_used: int
    citations: list[dict]
    tool_trace: list[dict]
    pending: dict | None
    answer: str
    status: str
    warning: str | None
    input_tokens: int
    output_tokens: int
    llm_calls: int


def _normalize_ticket_args(args: dict) -> dict:
    title = str(args.get("title") or "").strip()
    description = str(args.get("description") or "").strip()
    priority = str(args.get("priority") or "P2").strip().upper()
    if not title:
        raise ValueError("title 不能为空")
    if len(title) > 120:
        raise ValueError("title 不能超过 120 字")
    if not description:
        raise ValueError("description 不能为空")
    if len(description) > 2000:
        raise ValueError("description 不能超过 2000 字")
    if priority not in {"P1", "P2", "P3"}:
        raise ValueError("priority 只能是 P1 / P2 / P3")
    return {"title": title, "description": description, "priority": priority}


def call_llm_with_tools(settings: Settings, messages: list[dict]) -> dict:
    """One OpenAI-compatible chat completion round with tool definitions."""
    payload: dict[str, Any] = {
        "model": settings.llm_model,
        "messages": messages,
        "tools": TOOL_SCHEMAS,
        "tool_choice": "auto",
        "temperature": 0.1,
    }
    try:
        response = httpx.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={
                "Authorization": f"Bearer {settings.llm_api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=settings.llm_timeout,
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Agent LLM 请求失败：{type(exc).__name__}: {str(exc)[:140]}") from exc
    if response.status_code >= 400:
        detail = response.text[:200].replace("\n", " ").strip()
        raise RuntimeError(f"Agent LLM 返回 {response.status_code}：{detail}")
    try:
        payload = response.json()
        message = payload["choices"][0]["message"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("Agent LLM 响应格式异常") from exc

    usage = payload.get("usage") or {}
    result: dict[str, Any] = {
        "role": "assistant",
        "content": message.get("content") or "",
        "usage": {
            "input_tokens": int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or usage.get("output_tokens") or 0),
        },
    }
    raw_tool_calls = message.get("tool_calls") or []
    if raw_tool_calls:
        normalized = []
        for call in raw_tool_calls:
            function = call.get("function") or {}
            normalized.append(
                {
                    "id": call.get("id") or f"call_{uuid.uuid4().hex[:10]}",
                    "type": "function",
                    "function": {
                        "name": function.get("name") or "",
                        "arguments": function.get("arguments") or "{}",
                    },
                }
            )
        result["tool_calls"] = normalized
    return result


def _tool_search_knowledge(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    query: str,
    citations: list[dict],
) -> tuple[str, list[dict], str | None]:
    result = retrieve(settings, provider, vector_store, query, top_k=3)
    hits = result.get("hits") or []
    if not hits:
        return "知识库中没有检索到相关内容。不要编造答案，可以告知用户未找到并建议补充资料。", [], result.get("warning")
    base = len(citations)
    lines = []
    new_citations = []
    for offset, hit in enumerate(hits, start=1):
        number = base + offset
        location = hit["filename"]
        if hit.get("page"):
            location += f" / 第{hit['page']}页"
        if hit.get("section"):
            location += f" / {hit['section']}"
        lines.append(f"[{number}] 来源：{location}\n{hit['content']}")
        new_citations.append(
            {
                "n": number,
                "chunk_id": hit["id"],
                "doc_id": hit["doc_id"],
                "filename": hit["filename"],
                "page": hit.get("page"),
                "section": hit.get("section"),
                "chunk_index": hit["chunk_index"],
                "content": hit["content"],
                "bm25_score": hit["bm25_score"],
                "vector_score": hit["vector_score"],
                "rrf_score": hit["rrf_score"],
            }
        )
    text = "\n\n".join(lines)
    if result.get("warning"):
        text += f"\n\n[检索提示] {result['warning']}"
    return text, new_citations, result.get("warning")


def build_agent_graph(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    actor: str,
    chat_fn: ChatFn,
):
    """Compile the LangGraph state graph for one request."""

    def agent_node(state: AgentState) -> AgentState:
        steps = int(state.get("steps", 0))
        if steps >= settings.agent_max_steps:
            return {
                "answer": f"已达到最大推理步数上限（{settings.agent_max_steps} 步），已停止继续调用工具。请把问题拆小或补充信息后重试。",
                "status": "stopped_limit",
            }
        messages = list(state.get("messages", []))
        response = chat_fn(messages)
        usage = response.get("usage") or {}
        input_tokens = int(state.get("input_tokens", 0)) + int(usage.get("input_tokens") or 0)
        output_tokens = int(state.get("output_tokens", 0)) + int(usage.get("output_tokens") or 0)
        llm_calls = int(state.get("llm_calls", 0)) + 1
        assistant_message: dict[str, Any] = {
            "role": "assistant",
            "content": response.get("content") or "",
        }
        if response.get("tool_calls"):
            assistant_message["tool_calls"] = response["tool_calls"]
        messages.append(assistant_message)
        update: AgentState = {
            "messages": messages,
            "steps": steps + 1,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "llm_calls": llm_calls,
        }
        if not response.get("tool_calls"):
            answer = (response.get("content") or "").strip()
            update.update({"answer": answer or "（模型没有返回文本内容）", "status": "answered"})
        return update

    def tools_node(state: AgentState) -> AgentState:
        messages = list(state.get("messages", []))
        citations = list(state.get("citations", []))
        trace = list(state.get("tool_trace", []))
        used = int(state.get("tool_calls_used", 0))
        warning = state.get("warning")
        pending: dict | None = None
        limit_hit = False
        last_message = messages[-1] if messages else {}
        tool_calls = last_message.get("tool_calls") or []

        for call in tool_calls:
            if used >= settings.agent_max_tool_calls:
                limit_hit = True
                break
            used += 1
            call_id = call.get("id") or ""
            function = call.get("function") or {}
            name = function.get("name") or ""
            raw_arguments = function.get("arguments") or "{}"
            try:
                arguments = json.loads(raw_arguments) if isinstance(raw_arguments, str) else dict(raw_arguments)
                if not isinstance(arguments, dict):
                    raise ValueError("参数必须是 JSON 对象")
                parse_ok = True
            except Exception:  # noqa: BLE001
                arguments, parse_ok = {}, False

            if not parse_ok:
                messages.append(
                    {"role": "tool", "tool_call_id": call_id, "content": "工具参数不是合法的 JSON 对象，请修正后重试。"}
                )
                trace.append({"tool": name, "status": "invalid_json", "args": raw_arguments[:200]})
                continue

            if name == "search_knowledge":
                query = str(arguments.get("query") or "").strip()
                if not query:
                    messages.append({"role": "tool", "tool_call_id": call_id, "content": "缺少 query 参数。"})
                    trace.append({"tool": name, "status": "invalid_args", "args": arguments})
                    continue
                content, new_citations, tool_warning = _tool_search_knowledge(
                    settings, provider, vector_store, query, citations
                )
                citations.extend(new_citations)
                if tool_warning:
                    warning = f"{warning}；{tool_warning}" if warning else tool_warning
                messages.append({"role": "tool", "tool_call_id": call_id, "content": content})
                trace.append(
                    {
                        "tool": name,
                        "status": "ok",
                        "args": {"query": query},
                        "citations": len(new_citations),
                    }
                )
                continue

            if name == "get_ticket":
                ticket_id = str(arguments.get("ticket_id") or "").strip().upper()
                if not ticket_id:
                    messages.append({"role": "tool", "tool_call_id": call_id, "content": "缺少 ticket_id 参数。"})
                    trace.append({"tool": name, "status": "invalid_args", "args": arguments})
                    continue
                ticket = store.get_ticket(settings.db_path, ticket_id)
                if ticket:
                    messages.append(
                        {"role": "tool", "tool_call_id": call_id, "content": json.dumps(ticket, ensure_ascii=False)}
                    )
                    trace.append(
                        {
                            "tool": name,
                            "status": "ok",
                            "args": {"ticket_id": ticket_id},
                            "ticket": {"id": ticket["id"], "title": ticket["title"], "status": ticket["status"]},
                        }
                    )
                else:
                    messages.append({"role": "tool", "tool_call_id": call_id, "content": f"未找到工单 {ticket_id}。"})
                    trace.append({"tool": name, "status": "not_found", "args": {"ticket_id": ticket_id}})
                continue

            if name == "create_ticket":
                try:
                    normalized = _normalize_ticket_args(arguments)
                except ValueError as exc:
                    messages.append(
                        {"role": "tool", "tool_call_id": call_id, "content": f"参数校验失败：{exc}"}
                    )
                    trace.append({"tool": name, "status": "invalid_args", "args": arguments, "error": str(exc)})
                    continue
                pending_action = store.create_pending_action(
                    settings.db_path,
                    tool="create_ticket",
                    args=normalized,
                    actor=actor,
                    ttl_seconds=settings.pending_ttl_seconds,
                )
                store.audit(
                    settings.db_path,
                    actor,
                    "propose_create_ticket",
                    {"confirmation_id": pending_action["id"], "args": normalized},
                    "pending_confirmation",
                )
                pending = {
                    "id": pending_action["id"],
                    "tool": "create_ticket",
                    "args": normalized,
                    "actor": actor,
                    "expires_at": pending_action["expires_at"],
                    "summary": f"创建工单「{normalized['title']}」（优先级 {normalized['priority']}）",
                }
                trace.append(
                    {
                        "tool": name,
                        "status": "pending_confirmation",
                        "args": normalized,
                        "confirmation_id": pending_action["id"],
                    }
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": "已生成待确认的创建工单操作，等待用户人工确认；确认前尚未写入。",
                    }
                )
                break

            messages.append({"role": "tool", "tool_call_id": call_id, "content": f"未知工具：{name}"})
            trace.append({"tool": name or "(empty)", "status": "unknown_tool", "args": arguments})

        update: AgentState = {
            "messages": messages,
            "citations": citations,
            "tool_trace": trace,
            "tool_calls_used": used,
            "warning": warning,
        }
        if pending is not None:
            update.update(
                {
                    "pending": pending,
                    "status": "pending_confirmation",
                    "answer": f"准备创建工单「{pending['args']['title']}」（优先级 {pending['args']['priority']}）。请人工确认后才会真正创建。",
                }
            )
        elif limit_hit:
            update.update(
                {
                    "answer": f"已达到最大工具调用次数上限（{settings.agent_max_tool_calls} 次），已停止执行。",
                    "status": "stopped_limit",
                }
            )
        return update

    def route_after_agent(state: AgentState) -> str:
        if state.get("status") in {"answered", "stopped_limit"}:
            return END
        messages = state.get("messages") or []
        if messages and messages[-1].get("role") == "assistant" and messages[-1].get("tool_calls"):
            return "tools"
        return END

    def route_after_tools(state: AgentState) -> str:
        if state.get("pending") is not None or state.get("status") == "stopped_limit":
            return END
        return "agent"

    builder = StateGraph(AgentState)
    builder.add_node("agent", agent_node)
    builder.add_node("tools", tools_node)
    builder.add_edge(START, "agent")
    builder.add_conditional_edges("agent", route_after_agent, {"tools": "tools", END: END})
    builder.add_conditional_edges("tools", route_after_tools, {"agent": "agent", END: END})
    return builder.compile()


def _fallback_rag(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    message: str,
    reason: str,
) -> dict:
    # record=False: run_agent records ONE agent log (not a separate rag log)
    result = dict(run_query(settings, provider, vector_store, message, None, record=False))
    warning = reason
    if result.get("warning"):
        warning = f"{reason}；{result['warning']}"
    result.update(
        {
            "mode": "agent_fallback_rag",
            "status": "answered",
            "model": None,
            "steps": 0,
            "tool_trace": [],
            "tool_calls_used": 0,
            "pending_confirmation": None,
            "agent": True,
            "warning": warning,
            "llm_calls": 1 if result.get("input_tokens") else 0,
        }
    )
    return result


def _record_agent_log(
    settings: Settings,
    provider: EmbeddingProvider,
    actor: str,
    message: str,
    result: dict,
    *,
    extra_meta: dict | None = None,
) -> None:
    meta = {
        "tools": [entry.get("tool") for entry in (result.get("tool_trace") or [])],
        "llm_calls": result.get("llm_calls", 0),
        "tool_calls_used": result.get("tool_calls_used", 0),
    }
    if result.get("retrieval"):
        meta["retrieval"] = result["retrieval"]
    if extra_meta:
        meta.update(extra_meta)
    log_info = observability.record_query(
        settings,
        kind="agent",
        actor=actor,
        question=message,
        mode=result.get("mode"),
        status=result.get("status"),
        model=result.get("model"),
        embedding_model=provider.model,
        latency_ms=result.get("latency_ms", 0.0),
        retrieval_ms=result.get("retrieval_ms"),
        generation_ms=result.get("generation_ms"),
        input_tokens=result.get("input_tokens", 0),
        output_tokens=result.get("output_tokens", 0),
        steps=int(result.get("steps") or 0),
        tool_calls=int(result.get("tool_calls_used") or 0),
        citations_count=len(result.get("citations") or []),
        warning=result.get("warning"),
        meta=meta,
    )
    result.update(log_info)


def run_agent(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    message: str,
    *,
    actor: str = "demo-user",
    chat_fn: ChatFn | None = None,
) -> dict:
    """Run one Agent turn. Falls back to plain RAG when the LLM is unavailable."""
    started = time.perf_counter()
    message = message.strip()
    actor = (actor or "demo-user").strip()[:60] or "demo-user"

    def elapsed() -> float:
        return round((time.perf_counter() - started) * 1000, 1)

    if chat_fn is None and not settings.llm_enabled:
        result = _fallback_rag(
            settings,
            provider,
            vector_store,
            message,
            "未配置 LLM，Agent 模式已降级为知识库问答（无工具调用）。",
        )
        result["latency_ms"] = elapsed()
        store.audit(
            settings.db_path,
            actor,
            "agent_chat",
            {"message": message[:200], "status": "fallback_rag", "reason": "llm_not_configured"},
            "fallback_rag",
        )
        _record_agent_log(
            settings, provider, actor, message, result, extra_meta={"fallback_reason": "llm_not_configured"}
        )
        return result

    chat = chat_fn or (lambda messages: call_llm_with_tools(settings, messages))
    graph = build_agent_graph(settings, provider, vector_store, actor, chat)
    initial: AgentState = {
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": message},
        ],
        "steps": 0,
        "tool_calls_used": 0,
        "citations": [],
        "tool_trace": [],
        "pending": None,
        "answer": "",
        "status": "running",
        "warning": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "llm_calls": 0,
    }
    try:
        final_state = graph.invoke(initial, config={"recursion_limit": settings.agent_max_steps * 3 + 8})
    except Exception as exc:  # noqa: BLE001 - degrade safely to RAG
        result = _fallback_rag(
            settings,
            provider,
            vector_store,
            message,
            f"Agent 执行失败，已降级为知识库问答：{type(exc).__name__}: {str(exc)[:160]}",
        )
        result["latency_ms"] = elapsed()
        store.audit(
            settings.db_path,
            actor,
            "agent_chat",
            {"message": message[:200], "status": "fallback_rag", "error": type(exc).__name__},
            "fallback_rag",
        )
        _record_agent_log(
            settings,
            provider,
            actor,
            message,
            result,
            extra_meta={"fallback_reason": "llm_error", "error": type(exc).__name__},
        )
        return result

    status = final_state.get("status") or "answered"
    pending = final_state.get("pending")
    trace = final_state.get("tool_trace", [])
    answer = final_state.get("answer") or ""
    if status == "pending_confirmation" and pending is None:
        status = "error"
        answer = "待确认操作创建失败，未执行任何写操作。"

    result = {
        "question": message,
        "answer": answer,
        "mode": "agent_llm",
        "status": status,
        "model": settings.llm_model,
        "citations": final_state.get("citations", []),
        "tool_trace": trace,
        "tool_calls_used": final_state.get("tool_calls_used", 0),
        "steps": final_state.get("steps", 0),
        "pending_confirmation": pending,
        "warning": final_state.get("warning"),
        "latency_ms": elapsed(),
        "agent": True,
        "top_k": None,
        "input_tokens": int(final_state.get("input_tokens", 0)),
        "output_tokens": int(final_state.get("output_tokens", 0)),
        "llm_calls": int(final_state.get("llm_calls", 0)),
    }
    store.audit(
        settings.db_path,
        actor,
        "agent_chat",
        {
            "message": message[:200],
            "status": status,
            "steps": result["steps"],
            "tools": [entry.get("tool") for entry in trace],
            "confirmation_id": (pending or {}).get("id"),
        },
        status,
    )
    _record_agent_log(
        settings,
        provider,
        actor,
        message,
        result,
        extra_meta={"confirmation_id": (pending or {}).get("id")},
    )
    return result
