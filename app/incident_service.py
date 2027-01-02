"""Incident Copilot (v1.1): evidence-driven troubleshooting workflow on LangGraph.

Flow: triage / tool loop (health, logs, changes, runbooks) -> structured diagnosis
-> evidence validation -> optional ticket creation (human confirmation) ->
postmortem draft. Telemetry comes from ``incident_data`` (simulated fixtures)
and is exposed through read-only tools with explicit evidence IDs (E1, E2...).
Hypotheses must cite evidence IDs that actually exist in the collected evidence;
ungrounded hypotheses are dropped and counted instead of being presented as facts.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, TypedDict

import httpx
from langgraph.graph import END, START, StateGraph

from . import checkpointing, incident_data, observability, security, spotlight, store, telemetry, tracing
from .agent_service import call_llm_with_tools
from .config import Settings
from .contracts import parse_review_json
from .embeddings import EmbeddingProvider
from .guardrails import screen_question
from .prompts import (
    INCIDENT_DIAGNOSIS_PROMPT_VERSION,
    INCIDENT_DIAGNOSIS_SYSTEM_PROMPT,
    INCIDENT_PROMPT_VERSION,
    INCIDENT_SYSTEM_PROMPT_TEMPLATE,
)
from .query_service import retrieve, settings_budget_label
from .vector_store import QdrantVectorStore

MAX_EVIDENCE_ITEMS = 40
TICKET_INTENT_RE = re.compile(
    r"(创建|新建|登记|提交|开|提|建)\s*.{0,10}(工单|故障单)|建单|create\s+(an?\s+)?(incident\s+)?ticket",
    re.IGNORECASE,
)


def wants_ticket(message: str) -> bool:
    return bool(TICKET_INTENT_RE.search(message or ""))


def _priority_from_text(text: str) -> str | None:
    match = re.search(r"\bP([123])\b", text or "", re.IGNORECASE)
    return f"P{match.group(1)}" if match else None
TOOL_NAMES = (
    "list_services",
    "get_service_health",
    "query_logs",
    "get_recent_changes",
    "search_knowledge",
    "get_ticket",
    "create_ticket",
)


def _fn(name: str, description: str, props: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": props,
                "required": required,
                "additionalProperties": False,
            },
        },
    }


INCIDENT_TOOL_SCHEMAS: list[dict] = [
    _fn(
        "list_services",
        "列出纳管服务及其负责部门、等级与依赖关系。",
        {},
        [],
    ),
    _fn(
        "get_service_health",
        "查询服务在时间窗（默认 15 分钟）内的 QPS、错误率、P95 延迟、CPU/内存/磁盘指标与异常摘要，返回 evidence_id。",
        {
            "service": {"type": "string", "description": "服务名，例如 order-service"},
            "window_minutes": {"type": "integer", "description": "时间窗（分钟），默认 15，范围 1-1440"},
        },
        ["service"],
    ),
    _fn(
        "query_logs",
        "查询服务在时间窗内的日志（可按关键字和级别过滤），返回带 evidence_id 的日志列表。",
        {
            "service": {"type": "string", "description": "服务名"},
            "keyword": {"type": "string", "description": "关键字（可选，不区分大小写）"},
            "level": {"type": "string", "enum": ["", "ERROR", "WARN", "INFO"], "description": "日志级别（可选）"},
            "window_minutes": {"type": "integer", "description": "时间窗（分钟），默认 15"},
            "limit": {"type": "integer", "description": "最多返回条数，默认 8，最大 20"},
        },
        ["service"],
    ),
    _fn(
        "get_recent_changes",
        "查询服务在时间窗（默认 120 分钟）内的发布、配置、开关等变更记录（含变更单号与回滚方案），返回 evidence_id。",
        {
            "service": {"type": "string", "description": "服务名"},
            "window_minutes": {"type": "integer", "description": "时间窗（分钟），默认 120"},
        },
        ["service"],
    ),
    _fn(
        "search_knowledge",
        "检索企业内部知识库（故障排查 Runbook、变更规范等），返回带编号 [n] 与 evidence_id 的资料片段。",
        {"query": {"type": "string", "description": "检索问题或关键词"}},
        ["query"],
    ),
    _fn(
        "get_ticket",
        "按工单号查询工单详情，例如 INC-1001。",
        {"ticket_id": {"type": "string", "description": "工单号，例如 INC-1001"}},
        ["ticket_id"],
    ),
    _fn(
        "create_ticket",
        "创建故障工单（写操作）。调用后系统会暂停并等待人工确认，确认前不会真正写入。",
        {
            "title": {"type": "string", "description": "工单标题，简洁明确"},
            "description": {"type": "string", "description": "故障现象、影响范围、排查证据与建议"},
            "priority": {"type": "string", "enum": ["P1", "P2", "P3"], "description": "优先级：P1 核心业务不可用，P2 部分受影响，P3 低影响"},
        },
        ["title", "description"],
    ),
]

ChatFn = Callable[[list[dict]], dict]
DiagnoseFn = Callable[[dict], dict]


class IncidentState(TypedDict, total=False):
    messages: list[dict]
    steps: int
    tool_calls_used: int
    citations: list[dict]
    evidence: list[dict]
    tool_trace: list[dict]
    pending: dict | None
    diagnosis: dict | None
    dropped_ungrounded: int
    answer: str
    status: str
    warning: str | None
    input_tokens: int
    output_tokens: int
    llm_calls: int


def _parse_text_tool_calls(content: str) -> tuple[list[dict], str]:
    """Qwen sometimes emits <tools>{...}</tools> in content instead of tool_calls."""
    if not content or "<tools>" not in content:
        return [], content
    calls: list[dict] = []
    for block in re.findall(r"<tools>\s*(.*?)\s*</tools>", content, re.S):
        try:
            payload = json.loads(block)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        name = str(payload.get("name") or "").strip()
        if not name:
            continue
        arguments = payload.get("arguments")
        if arguments is None:
            arguments = payload.get("parameters") or {}
        args_text = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
        calls.append(
            {
                "id": f"text_call_{uuid.uuid4().hex[:10]}",
                "type": "function",
                "function": {"name": name, "arguments": args_text},
            }
        )
    cleaned = re.sub(r"<tools>.*?</tools>", "", content, flags=re.S).strip()
    return calls, cleaned


def build_system_prompt() -> str:
    lines = []
    for item in incident_data.list_services():
        deps = "、".join(item.get("dependencies") or []) or "无"
        lines.append(
            f"- {item['service']}（{item['title']}；负责部门 {item['owner_department']}；等级 {item['tier']}；依赖：{deps}）"
        )
    return INCIDENT_SYSTEM_PROMPT_TEMPLATE.format(services="\n".join(lines))


def _clean_service_arg(raw: Any) -> str:
    value = str(raw or "").strip().lower().replace("_", "-")
    return value


def _int_arg(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def _fit_text(text: str, limit: int) -> str:
    limit = max(200, int(limit))
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 16)] + "…[输出已截断]"


def _add_evidence(
    evidence: list[dict],
    *,
    kind: str,
    tool: str,
    title: str,
    summary: str,
    data: dict,
    service: str | None = None,
) -> str:
    evidence_id = f"E{len(evidence) + 1}"
    item: dict[str, Any] = {
        "id": evidence_id,
        "type": kind,
        "tool": tool,
        "title": title[:200],
        "summary": str(summary or "")[:400],
        "source": f"incident://{kind}/{service or 'global'}",
        "data": data,
    }
    if service:
        item["service"] = service
    evidence.append(item)
    return evidence_id


def _execute_search_knowledge(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    query: str,
    evidence: list[dict],
    citations: list[dict],
    acl: dict,
) -> tuple[str, int, str | None]:
    result = retrieve(settings, provider, vector_store, query, top_k=3, acl=acl)
    hits = result.get("hits") or []
    warning = result.get("warning")
    if not hits:
        return "知识库中没有检索到相关内容，不要编造；可如实说明未找到 Runbook。", 0, warning
    base = len(citations)
    lines: list[str] = []
    added = 0
    for offset, hit in enumerate(hits, start=1):
        number = base + offset
        location = hit["filename"]
        if hit.get("page"):
            location += f" / 第{hit['page']}页"
        if hit.get("section"):
            location += f" / {hit['section']}"
        evidence_id = _add_evidence(
            evidence,
            kind="knowledge",
            tool="search_knowledge",
            title=f"{hit['filename']}" + (f" / {hit['section']}" if hit.get("section") else ""),
            summary=hit["content"][:260],
            data={
                "filename": hit["filename"],
                "page": hit.get("page"),
                "section": hit.get("section"),
                "snippet": hit["content"][:400],
            },
        )
        lines.append(f"[{number}] (evidence_id={evidence_id}) 来源：{location}\n{hit['content']}")
        citations.append(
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
                "department": hit.get("department"),
                "classification": hit.get("classification"),
                "evidence_id": evidence_id,
            }
        )
        added += 1
    text = "\n\n".join(lines)
    if warning:
        text += f"\n\n[检索提示] {warning}"
    return text, added, warning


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


def validate_diagnosis(
    payload: dict, evidence: list[dict], known_services: set[str]
) -> tuple[dict, int, int, list[str]]:
    """Validate and normalise model diagnosis against collected evidence.

    Returns ``(diagnosis, dropped_ungrounded, raw_hypothesis_count, invalid_ids)``.
    Hypotheses that cite no existing evidence ID are dropped (not shown as facts).
    """
    if not isinstance(payload, dict):
        raise ValueError("诊断输出不是 JSON 对象")
    by_id = {str(item["id"]).upper(): item for item in evidence}
    invalid_ids: list[str] = []
    raw_hypotheses = payload.get("hypotheses")
    if isinstance(raw_hypotheses, dict):
        raw_hypotheses = [raw_hypotheses]
    if not isinstance(raw_hypotheses, list):
        raw_hypotheses = []
    raw_hypotheses = raw_hypotheses[:6]
    dropped = 0
    hypotheses: list[dict] = []
    for item in raw_hypotheses:
        if not isinstance(item, dict):
            dropped += 1
            continue
        cause = str(item.get("cause") or "").strip()[:400]
        if not cause:
            dropped += 1
            continue
        raw_ids = item.get("evidence_ids")
        if isinstance(raw_ids, str):
            raw_ids = re.findall(r"E\d+", raw_ids.upper())
        if not isinstance(raw_ids, list):
            raw_ids = []
        cited: list[str] = []
        bad: list[str] = []
        for value in raw_ids:
            token = str(value or "").strip().upper()
            if not token:
                continue
            if token in by_id:
                if token not in cited:
                    cited.append(token)
            else:
                if token not in bad:
                    bad.append(token)
                if token not in invalid_ids:
                    invalid_ids.append(token)
        if not cited:
            dropped += 1
            continue
        try:
            confidence = float(item.get("confidence"))
        except (TypeError, ValueError):
            confidence = 0.5
        confidence = round(max(0.0, min(1.0, confidence)), 2)
        hypotheses.append(
            {
                "cause": cause,
                "confidence": confidence,
                "evidence_ids": cited,
                "invalid_evidence_ids": bad,
                "grounded": True,
                "reasoning": str(item.get("reasoning") or "").strip()[:600],
                "check": str(item.get("check") or "").strip()[:300],
            }
        )
    hypotheses.sort(key=lambda item: item["confidence"], reverse=True)
    hypotheses = hypotheses[:4]

    summary = str(payload.get("summary") or "").strip()[:600]
    severity = str(payload.get("severity") or "").strip().upper()
    if severity not in {"P1", "P2", "P3"}:
        severity = None
    service_raw = payload.get("affected_service")
    affected_service = incident_data.normalize_service(str(service_raw)) if service_raw else None
    if not affected_service:
        for item in evidence:
            if item.get("service"):
                affected_service = item["service"]
                break
    if affected_service and affected_service not in known_services:
        affected_service = None

    actions: list[dict] = []
    raw_actions = payload.get("recommended_actions")
    if isinstance(raw_actions, dict):
        raw_actions = [raw_actions]
    if not isinstance(raw_actions, list):
        raw_actions = []
    for item in raw_actions[:5]:
        if not isinstance(item, dict):
            continue
        action = str(item.get("action") or "").strip()[:400]
        if not action:
            continue
        risk = str(item.get("risk") or "medium").strip().lower()
        if risk not in {"low", "medium", "high"}:
            risk = "medium"
        requires = item.get("requires_approval")
        requires_bool = requires if isinstance(requires, bool) else str(requires).strip().lower() in {"1", "true", "yes"}
        actions.append(
            {
                "action": action,
                "risk": risk,
                "requires_approval": requires_bool,
                "rationale": str(item.get("rationale") or "").strip()[:400],
            }
        )

    missing: list[str] = []
    raw_missing = payload.get("missing_info")
    if isinstance(raw_missing, str):
        raw_missing = [raw_missing]
    if isinstance(raw_missing, list):
        missing = [str(x).strip()[:200] for x in raw_missing if str(x).strip()][:6]

    # If metrics are normal and there are no abnormal logs / change records, any
    # root-cause hypothesis is speculative over-diagnosis: drop it deterministically.
    metrics_items = [item for item in evidence if item.get("type") == "metrics"]
    shown_fault = False
    for item in evidence:
        data = item.get("data") or {}
        if item.get("type") == "metrics" and (
            data.get("status") == "anomaly" or (data.get("anomalies") or [])
        ):
            shown_fault = True
        elif item.get("type") == "logs":
            if any(str(entry.get("level") or "").upper() in {"ERROR", "WARN"} for entry in (data.get("logs") or [])):
                shown_fault = True
        elif item.get("type") == "changes" and (data.get("changes") or []):
            shown_fault = True
    no_fault_evidence = bool(metrics_items) and not shown_fault
    speculative_dropped = 0
    if no_fault_evidence and hypotheses:
        speculative_dropped = len(hypotheses)
        hypotheses = []

    if not summary:
        summary = "未发现可由当前证据支持的问题根因。" if not hypotheses else "已根据证据生成初步诊断。"
    diagnosis = {
        "summary": summary,
        "severity": severity,
        "affected_service": affected_service,
        "hypotheses": hypotheses,
        "recommended_actions": actions,
        "missing_info": missing,
        "no_fault_evidence": no_fault_evidence,
        "speculative_dropped": speculative_dropped,
    }
    return diagnosis, dropped, len(raw_hypotheses), invalid_ids


def format_diagnosis_answer(
    diagnosis: dict,
    *,
    pending: dict | None = None,
    warning: str | None = None,
) -> str:
    lines = ["【初步诊断（辅助参考，需值班工程师确认）】"]
    meta = []
    if diagnosis.get("affected_service"):
        meta.append(f"服务 {diagnosis['affected_service']}")
    if diagnosis.get("severity"):
        meta.append(f"建议优先级 {diagnosis['severity']}")
    if meta:
        lines.append(" · ".join(meta))
    lines.append(str(diagnosis.get("summary") or "").strip())
    hypotheses = diagnosis.get("hypotheses") or []
    if hypotheses:
        lines.append("")
        lines.append("【根因假设（按置信度）】")
        for index, item in enumerate(hypotheses, start=1):
            ids = "、".join(item.get("evidence_ids") or [])
            lines.append(f"{index}. {item['cause']}（置信度 {item.get('confidence', 0):.2f}，证据：{ids}）")
            if item.get("reasoning"):
                lines.append(f"   依据：{item['reasoning']}")
            if item.get("check"):
                lines.append(f"   验证：{item['check']}")
    else:
        lines.append("未发现可由当前证据支持的问题根因（请结合证据人工确认）。")
    actions = diagnosis.get("recommended_actions") or []
    if actions:
        lines.append("")
        lines.append("【建议处置（仅建议，系统未执行）】")
        risk_labels = {"low": "低", "medium": "中", "high": "高"}
        for index, item in enumerate(actions, start=1):
            approval = "需人工审批" if item.get("requires_approval") else "无需审批（仅人工执行）"
            lines.append(f"{index}. {item['action']}（风险：{risk_labels.get(item.get('risk'), item.get('risk'))}；{approval}）")
            if item.get("rationale"):
                lines.append(f"   理由：{item['rationale']}")
    missing = diagnosis.get("missing_info") or []
    if missing:
        lines.append("")
        lines.append("【待补充信息】")
        for item in missing:
            lines.append(f"- {item}")
    if pending:
        args = pending.get("args") or {}
        lines.append("")
        lines.append(
            f"已生成待确认工单「{args.get('title', '')}」（优先级 {args.get('priority', 'P2')}），需审批人确认后才会写入。"
        )
    if warning:
        lines.append("")
        lines.append(f"提示：{warning}")
    return "\n".join(lines)


def _post_json_chat(settings: Settings, system_prompt: str, user_content: str) -> tuple[str, dict]:
    with tracing.span(
        settings,
        "gen_ai.chat",
        {
            "gen_ai.system": "openai_compatible",
            "gen_ai.request.model": settings.llm_model,
            "gen_ai.operation.name": "incident_diagnosis",
        },
    ):
        response = httpx.post(
            f"{settings.llm_base_url}/chat/completions",
            headers={
                "Authorization": f"Bearer {settings.llm_api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": settings.llm_model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content},
                ],
                "temperature": 0.1,
            },
            timeout=settings.llm_timeout,
        )
    if response.status_code >= 400:
        detail = response.text[:200].replace("\n", " ").strip()
        raise RuntimeError(f"诊断 LLM 返回 {response.status_code}：{detail}")
    try:
        payload = response.json()
        content = payload["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("诊断 LLM 响应格式异常") from exc
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("诊断 LLM 返回空内容")
    usage = payload.get("usage") or {}
    tokens = {
        "input_tokens": int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("completion_tokens") or usage.get("output_tokens") or 0),
    }
    return content, tokens


def _diagnose_with_llm(settings: Settings, context: dict) -> dict:
    evidence_payload = []
    for item in context.get("evidence") or []:
        data = item.get("data") or {}
        evidence_payload.append(
            {
                "evidence_id": item["id"],
                "type": item.get("type"),
                "title": item.get("title"),
                "service": item.get("service"),
                "summary": item.get("summary"),
                "data": data,
            }
        )
    user_content = (
        spotlight.wrap_tool_payload(
            json.dumps(
                {
                    "question": context.get("question") or "",
                    "evidence": evidence_payload,
                    "draft": (context.get("draft") or "")[:1200],
                },
                ensure_ascii=False,
            ),
            settings,
        )
    )
    last_error: Exception | None = None
    for _ in range(max(0, settings.incident_json_retries) + 1):
        try:
            content, tokens = _post_json_chat(settings, INCIDENT_DIAGNOSIS_SYSTEM_PROMPT, user_content)
            payload = parse_review_json(content)
            return {"payload": payload, **tokens, "raw": content[:4000]}
        except Exception as exc:  # noqa: BLE001 - retry JSON / transient errors
            last_error = exc
    raise RuntimeError(f"结构化诊断失败：{type(last_error).__name__}: {str(last_error)[:200]}")


def build_incident_graph(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    actor: str,
    current_question: str,
    *,
    chat_fn: ChatFn,
    diagnose_fn: DiagnoseFn,
    scenario: str = "none",
    prefetch_service: str | None = None,
    acl: dict | None = None,
    user: dict | None = None,
    thread_id: str | None = None,
    checkpointer: Any | None = None,
):
    acl = acl or {"is_admin": True, "departments": None, "classifications": None}

    def prefetch_node(state: IncidentState) -> IncidentState:
        """Deterministic first pass: always gather health + ERROR logs + recent changes
        for the mentioned service so the LLM starts from real evidence instead of
        relying on the model to remember every required tool call."""
        if not prefetch_service or state.get("evidence"):
            return {}
        if prefetch_service not in incident_data.SERVICES:
            return {}
        messages = list(state.get("messages") or [])
        evidence = list(state.get("evidence") or [])
        trace = list(state.get("tool_trace") or [])
        calls: list[dict] = []
        tool_messages: list[dict] = []
        limit_chars = settings.incident_tool_max_chars

        def add_call(name: str, args: dict, content_payload: dict | str) -> None:
            call_id = f"pre_{name}_{uuid.uuid4().hex[:6]}"
            calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                }
            )
            text = content_payload if isinstance(content_payload, str) else json.dumps(content_payload, ensure_ascii=False)
            tool_messages.append(
                {"role": "tool", "tool_call_id": call_id,
                 "content": _fit_text(spotlight.wrap_tool_payload(text, settings), limit_chars)}
            )

        health = telemetry.get_service_health(settings, prefetch_service, 15, scenario=scenario)
        anomalies = health.get("anomalies") or []
        ev_health = _add_evidence(
            evidence,
            kind="metrics",
            tool="get_service_health",
            title=f"{prefetch_service} 健康指标（近 15 分钟）",
            summary="；".join(anomalies) if anomalies else "指标在正常范围，未检测到异常",
            data=health,
            service=prefetch_service,
        )
        add_call(
            "get_service_health",
            {"service": prefetch_service, "window_minutes": 15},
            {"evidence_id": ev_health, **health},
        )
        trace.append(
            {
                "tool": "get_service_health",
                "status": "ok",
                "args": {"service": prefetch_service, "window_minutes": 15},
                "evidence_id": ev_health,
                "anomalies": len(anomalies),
                "prefetch": True,
            }
        )

        logs = telemetry.get_logs(settings, 
            prefetch_service, level="ERROR", window_minutes=30, limit=8, scenario=scenario
        )
        logs_list = logs.get("logs") or []
        if logs_list:
            log_summary = f"命中 {logs['matched']} 条日志；" + "；".join(
                f"[{entry['level']}] {entry['message'][:80]}" for entry in logs_list[:2]
            )
            ev_logs = _add_evidence(
                evidence,
                kind="logs",
                tool="query_logs",
                title=f"{prefetch_service} ERROR 日志（近 30 分钟）",
                summary=log_summary,
                data=logs,
                service=prefetch_service,
            )
            add_call(
                "query_logs",
                {"service": prefetch_service, "level": "ERROR", "window_minutes": 30},
                {"evidence_id": ev_logs, **logs},
            )
            trace.append(
                {
                    "tool": "query_logs",
                    "status": "ok",
                    "args": {"service": prefetch_service, "level": "ERROR", "window_minutes": 30},
                    "matched": logs["matched"],
                    "evidence_id": ev_logs,
                    "prefetch": True,
                }
            )
        else:
            add_call(
                "query_logs",
                {"service": prefetch_service, "level": "ERROR", "window_minutes": 30},
                {**logs, "note": "窗口内没有 ERROR 级别日志"},
            )
            trace.append(
                {
                    "tool": "query_logs",
                    "status": "ok",
                    "args": {"service": prefetch_service, "level": "ERROR", "window_minutes": 30},
                    "matched": 0,
                    "prefetch": True,
                }
            )

        changes = telemetry.get_recent_changes(settings, prefetch_service, 120, scenario=scenario)
        change_list = changes.get("changes") or []
        if change_list:
            change_summary = f"窗口内 {len(change_list)} 条变更；" + "；".join(
                f"{item['change_id']} {item['title']}" for item in change_list[:3]
            )
            ev_changes = _add_evidence(
                evidence,
                kind="changes",
                tool="get_recent_changes",
                title=f"{prefetch_service} 最近变更（近 120 分钟）",
                summary=change_summary,
                data=changes,
                service=prefetch_service,
            )
            add_call(
                "get_recent_changes",
                {"service": prefetch_service, "window_minutes": 120},
                {"evidence_id": ev_changes, **changes},
            )
            trace.append(
                {
                    "tool": "get_recent_changes",
                    "status": "ok",
                    "args": {"service": prefetch_service, "window_minutes": 120},
                    "changes": len(change_list),
                    "evidence_id": ev_changes,
                    "prefetch": True,
                }
            )
        else:
            add_call(
                "get_recent_changes",
                {"service": prefetch_service, "window_minutes": 120},
                {**changes, "note": "窗口内没有变更记录"},
            )
            trace.append(
                {
                    "tool": "get_recent_changes",
                    "status": "ok",
                    "args": {"service": prefetch_service, "window_minutes": 120},
                    "changes": 0,
                    "prefetch": True,
                }
            )

        messages.append({"role": "assistant", "content": "", "tool_calls": calls})
        messages.extend(tool_messages)
        return {
            "messages": messages,
            "evidence": evidence,
            "tool_trace": trace,
            "tool_calls_used": int(state.get("tool_calls_used", 0)) + len(calls),
        }

    def agent_node(state: IncidentState) -> IncidentState:
        steps = int(state.get("steps", 0))
        if steps >= settings.agent_max_steps:
            return {
                "answer": f"已达到最大排查步数上限（{settings.agent_max_steps} 步），停止继续调用工具。",
                "status": "stopped_limit",
            }
        messages = list(state.get("messages", []))
        response = chat_fn(messages)
        usage = response.get("usage") or {}
        update: IncidentState = {
            "steps": steps + 1,
            "input_tokens": int(state.get("input_tokens", 0)) + int(usage.get("input_tokens") or 0),
            "output_tokens": int(state.get("output_tokens", 0)) + int(usage.get("output_tokens") or 0),
            "llm_calls": int(state.get("llm_calls", 0)) + 1,
        }
        content = response.get("content") or ""
        raw_calls = response.get("tool_calls") or []
        if not raw_calls:
            parsed_calls, cleaned = _parse_text_tool_calls(content)
            if parsed_calls:
                raw_calls = parsed_calls
                content = cleaned
        assistant_message: dict[str, Any] = {
            "role": "assistant",
            "content": content,
        }
        if raw_calls:
            assistant_message["tool_calls"] = raw_calls
        else:
            answer = content.strip()
            if answer:
                update["answer"] = answer
            update["status"] = "answered"
        messages.append(assistant_message)
        update["messages"] = messages
        return update

    def tools_node(state: IncidentState) -> IncidentState:
        messages = list(state.get("messages", []))
        evidence = list(state.get("evidence") or [])
        citations = list(state.get("citations") or [])
        trace = list(state.get("tool_trace") or [])
        used = int(state.get("tool_calls_used", 0))
        warning = state.get("warning")
        pending: dict | None = None
        limit_hit = False
        last_message = messages[-1] if messages else {}
        tool_calls = last_message.get("tool_calls") or []
        limit_chars = settings.incident_tool_max_chars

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

            def tool_result(content: str) -> None:
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": _fit_text(spotlight.wrap_tool_payload(content, settings), limit_chars),
                    }
                )

            if name == "list_services":
                services = [
                    {
                        "service": item["service"],
                        "title": item["title"],
                        "owner_department": item["owner_department"],
                        "tier": item["tier"],
                        "dependencies": item["dependencies"],
                    }
                    for item in incident_data.list_services()
                ]
                tool_result(json.dumps({"services": services}, ensure_ascii=False))
                trace.append({"tool": name, "status": "ok", "args": {}})
                continue

            if name == "get_service_health":
                service_key = incident_data.normalize_service(_clean_service_arg(arguments.get("service")))
                if not service_key:
                    available = "、".join(SERVICE_ORDER())
                    tool_result(f"未知服务：{arguments.get('service')!r}。可用服务：{available}")
                    trace.append({"tool": name, "status": "unknown_service", "args": {"service": arguments.get("service")}})
                    continue
                window = _int_arg(arguments.get("window_minutes"), 15, 1, 1440)
                data = telemetry.get_service_health(settings, service_key, window, scenario=scenario)
                anomalies = data.get("anomalies") or []
                summary = "；".join(anomalies) if anomalies else "指标在正常范围，未检测到异常"
                evidence_id = _add_evidence(
                    evidence,
                    kind="metrics",
                    tool=name,
                    title=f"{service_key} 健康指标（近 {window} 分钟）",
                    summary=summary,
                    data=data,
                    service=service_key,
                )
                tool_result(json.dumps({"evidence_id": evidence_id, **data}, ensure_ascii=False))
                trace.append(
                    {
                        "tool": name,
                        "status": "ok",
                        "args": {"service": service_key, "window_minutes": window},
                        "evidence_id": evidence_id,
                        "anomalies": len(anomalies),
                    }
                )
                continue

            if name == "query_logs":
                service_key = incident_data.normalize_service(_clean_service_arg(arguments.get("service")))
                if not service_key:
                    tool_result(f"未知服务：{arguments.get('service')!r}。可用服务：{SERVICE_ORDER_TEXT}")
                    trace.append({"tool": name, "status": "unknown_service", "args": {"service": arguments.get("service")}})
                    continue
                level = str(arguments.get("level") or "").strip().upper()
                if level and level not in {"ERROR", "WARN", "INFO"}:
                    tool_result("level 只能是 ERROR / WARN / INFO 或留空。")
                    trace.append({"tool": name, "status": "invalid_args", "args": {"level": level}})
                    continue
                keyword = str(arguments.get("keyword") or "").strip()
                window = _int_arg(arguments.get("window_minutes"), 15, 1, 1440)
                limit = _int_arg(arguments.get("limit"), 8, 1, 20)
                data = telemetry.get_logs(settings, 
                    service_key, keyword=keyword, level=level, window_minutes=window, limit=limit, scenario=scenario
                )
                logs = data.get("logs") or []
                args_trace = {
                    "service": service_key,
                    "keyword": keyword,
                    "level": level,
                    "window_minutes": window,
                    "limit": limit,
                }
                if logs:
                    summary = f"命中 {data['matched']} 条日志；" + "；".join(
                        f"[{entry['level']}] {entry['message'][:80]}" for entry in logs[:2]
                    )
                    evidence_id = _add_evidence(
                        evidence,
                        kind="logs",
                        tool=name,
                        title=f"{service_key} 日志（近 {window} 分钟）",
                        summary=summary,
                        data=data,
                        service=service_key,
                    )
                    tool_result(json.dumps({"evidence_id": evidence_id, **data}, ensure_ascii=False))
                    trace.append(
                        {"tool": name, "status": "ok", "args": args_trace, "matched": data["matched"], "evidence_id": evidence_id}
                    )
                else:
                    tool_result(json.dumps({**data, "note": "窗口内没有匹配日志"}, ensure_ascii=False))
                    trace.append({"tool": name, "status": "ok", "args": args_trace, "matched": 0})
                continue

            if name == "get_recent_changes":
                service_key = incident_data.normalize_service(_clean_service_arg(arguments.get("service")))
                if not service_key:
                    tool_result(f"未知服务：{arguments.get('service')!r}。可用服务：{SERVICE_ORDER_TEXT}")
                    trace.append({"tool": name, "status": "unknown_service", "args": {"service": arguments.get("service")}})
                    continue
                window = _int_arg(arguments.get("window_minutes"), 120, 1, 1440)
                data = telemetry.get_recent_changes(settings, service_key, window_minutes=window, scenario=scenario)
                changes = data.get("changes") or []
                if changes:
                    summary = f"窗口内 {len(changes)} 条变更；" + "；".join(
                        f"{item['change_id']} {item['title']}" for item in changes[:3]
                    )
                    evidence_id = _add_evidence(
                        evidence,
                        kind="changes",
                        tool=name,
                        title=f"{service_key} 最近变更（近 {window} 分钟）",
                        summary=summary,
                        data=data,
                        service=service_key,
                    )
                    tool_result(json.dumps({"evidence_id": evidence_id, **data}, ensure_ascii=False))
                    trace.append(
                        {"tool": name, "status": "ok", "args": {"service": service_key, "window_minutes": window}, "changes": len(changes), "evidence_id": evidence_id}
                    )
                else:
                    tool_result(json.dumps({**data, "note": "窗口内没有变更记录"}, ensure_ascii=False))
                    trace.append(
                        {"tool": name, "status": "ok", "args": {"service": service_key, "window_minutes": window}, "changes": 0}
                    )
                continue

            if name == "search_knowledge":
                query = str(arguments.get("query") or "").strip()
                if not query:
                    tool_result("缺少 query 参数。")
                    trace.append({"tool": name, "status": "invalid_args", "args": arguments})
                    continue
                content, added, tool_warning = _execute_search_knowledge(
                    settings, provider, vector_store, query, evidence, citations, acl
                )
                if tool_warning:
                    warning = f"{warning}；{tool_warning}" if warning else tool_warning
                tool_result(content)
                trace.append({"tool": name, "status": "ok", "args": {"query": query}, "citations": added})
                continue

            if name == "get_ticket":
                ticket_id = str(arguments.get("ticket_id") or "").strip().upper()
                if not ticket_id:
                    tool_result("缺少 ticket_id 参数。")
                    trace.append({"tool": name, "status": "invalid_args", "args": arguments})
                    continue
                ticket = store.get_ticket(settings.db_path, ticket_id)
                if ticket and not security.can_view_ticket(user, ticket):
                    tool_result("无权限查看该工单（受部门或角色限制），请如实告知用户。")
                    trace.append({"tool": name, "status": "forbidden", "args": {"ticket_id": ticket_id}})
                    store.audit(settings.db_path, actor, "tool_get_ticket", {"ticket_id": ticket_id, "source": "incident"}, "forbidden")
                    continue
                if ticket:
                    tool_result(json.dumps(ticket, ensure_ascii=False))
                    trace.append(
                        {"tool": name, "status": "ok", "args": {"ticket_id": ticket_id}, "ticket": {"id": ticket["id"], "title": ticket["title"], "status": ticket["status"]}}
                    )
                else:
                    tool_result(f"未找到工单 {ticket_id}。")
                    trace.append({"tool": name, "status": "not_found", "args": {"ticket_id": ticket_id}})
                continue

            if name == "create_ticket":
                try:
                    normalized = _normalize_ticket_args(arguments)
                except ValueError as exc:
                    tool_result(f"参数校验失败：{exc}")
                    trace.append({"tool": name, "status": "invalid_args", "args": arguments, "error": str(exc)})
                    continue
                # P1-4 trajectory invariant: no ticket proposal without runtime
                # evidence (health metrics / ERROR logs / recent changes). This
                # prevents the model from opening incidents on bare assertions.
                if not any(item.get("type") in {"metrics", "logs", "changes"} for item in evidence):
                    tool_result(
                        "当前没有任何运行时证据（健康指标 / ERROR 日志 / 最近变更）。"
                        "请先调用取证工具收集证据，再创建工单。"
                    )
                    trace.append({"tool": name, "status": "no_evidence", "args": normalized})
                    continue
                if security.is_anonymous(user):
                    department = "engineering"
                else:
                    department = str(user.get("department") or "engineering")
                normalized["department"] = department
                pending_action = store.create_pending_action(
                    settings.db_path,
                    tool="create_ticket",
                    args=normalized,
                    actor=actor,
                    ttl_seconds=settings.pending_ttl_seconds,
                    thread_id=thread_id,
                    tool_call_id=call_id,
                )
                store.audit(
                    settings.db_path,
                    actor,
                    "propose_create_ticket",
                    {"confirmation_id": pending_action["id"], "args": normalized, "source": "incident"},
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
                tool_result("已生成待确认的创建工单操作，等待审批人确认；确认前尚未写入。")
                break

            tool_result(f"未知工具：{name}")
            trace.append({"tool": name or "(empty)", "status": "unknown_tool", "args": arguments})

        update: IncidentState = {
            "messages": messages,
            "citations": citations,
            "evidence": evidence,
            "tool_trace": trace,
            "tool_calls_used": used,
            "warning": warning,
        }
        if pending is not None:
            update.update(
                {
                    "pending": pending,
                    "status": "pending_confirmation",
                    "answer": f"准备创建工单「{pending['args']['title']}」（优先级 {pending['args']['priority']}）。请审批人确认后才会写入。",
                }
            )
        elif limit_hit:
            update.update(
                {
                    "answer": f"已达到最大工具调用次数上限（{settings.agent_max_tool_calls} 次），停止继续排查。",
                    "status": "stopped_limit",
                }
            )
        return update

    def diagnose_node(state: IncidentState) -> IncidentState:
        evidence = list(state.get("evidence") or [])
        draft = state.get("answer") or ""
        pending = state.get("pending")
        warning = state.get("warning")
        operational = [item for item in evidence if item.get("type") in {"metrics", "logs", "changes"}]
        if not operational:
            fallback = draft or "目前没有收集到任何遥测证据，无法给出基于证据的诊断，请补充服务名或现象后重试。"
            return {
                "answer": fallback,
                "status": state.get("status") or "answered",
                "diagnosis": None,
                "dropped_ungrounded": 0,
            }
        try:
            result = diagnose_fn(
                {
                    "question": current_question,
                    "evidence": evidence,
                    "draft": draft,
                }
            )
            if isinstance(result, dict) and "payload" in result:
                payload = result.get("payload")
                extra_in = int(result.get("input_tokens") or 0)
                extra_out = int(result.get("output_tokens") or 0)
            else:
                payload = result
                extra_in = extra_out = 0
            diagnosis, dropped, raw_count, invalid_ids = validate_diagnosis(
                payload, evidence, set(incident_data.SERVICES)
            )
            notes: list[str] = []
            if warning:
                notes.append(warning)
            if invalid_ids:
                notes.append(f"模型引用了不存在的证据编号 {', '.join(invalid_ids)}，已忽略这些编号。")
            if dropped:
                notes.append(f"已丢弃 {dropped} 条无法对应到现有证据的根因假设。")
            speculative = int(diagnosis.get("speculative_dropped") or 0)
            if speculative:
                notes.append(f"证据显示指标正常且无异常日志/变更，已将 {speculative} 条推测性根因假设置空（按未发现故障处理）。")
            if diagnosis.get("no_fault_evidence"):
                status = "diagnosed"
            elif raw_count > 0 and not diagnosis["hypotheses"]:
                status = "ungrounded"
                notes.append("所有根因假设均缺少可验证证据，未作为结论输出；请人工排查。")
            else:
                status = "diagnosed"
            if pending:
                status = "pending_confirmation"
            answer = format_diagnosis_answer(
                diagnosis, pending=pending, warning="；".join(notes) if notes else None
            )
            update: IncidentState = {
                "diagnosis": diagnosis,
                "dropped_ungrounded": dropped,
                "answer": answer,
                "status": status,
                "warning": "；".join(notes) if notes else None,
                "input_tokens": int(state.get("input_tokens", 0)) + extra_in,
                "output_tokens": int(state.get("output_tokens", 0)) + extra_out,
                "llm_calls": int(state.get("llm_calls", 0)) + 1,
            }
            return update
        except Exception as exc:  # noqa: BLE001 - degrade to evidence list + draft
            note = f"结构化诊断失败（{type(exc).__name__}: {str(exc)[:140]}），已保留证据与草稿供人工判断。"
            if pending:
                args = pending.get("args") or {}
                answer = f"已生成待确认工单「{args.get('title', '')}」（优先级 {args.get('priority', 'P2')}），需审批人确认后才会写入。\n{note}"
                status = "pending_confirmation"
            else:
                answer = (draft or "已收集证据但未能生成结构化诊断，请查看证据列表人工判断。") + f"\n\n提示：{note}"
                status = "answered"
            combined = f"{warning}；{note}" if warning else note
            return {
                "diagnosis": None,
                "dropped_ungrounded": 0,
                "answer": answer,
                "status": status,
                "warning": combined,
            }

    def _has_operational_evidence(state: IncidentState) -> bool:
        return any(
            item.get("type") in {"metrics", "logs", "changes"}
            for item in (state.get("evidence") or [])
        )

    def route_after_agent(state: IncidentState) -> str:
        messages = state.get("messages") or []
        last = messages[-1] if messages else {}
        if state.get("status") == "stopped_limit":
            return "diagnose" if _has_operational_evidence(state) else END
        if last.get("role") == "assistant" and last.get("tool_calls"):
            return "tools"
        # Knowledge-only questions (HR/VPN policy etc.) stay a normal cited answer.
        if _has_operational_evidence(state):
            return "diagnose"
        return END

    def route_after_tools(state: IncidentState) -> str:
        if state.get("status") == "stopped_limit":
            return "diagnose" if _has_operational_evidence(state) else END
        if state.get("pending") is not None:
            return "diagnose" if _has_operational_evidence(state) else END
        return "agent"

    builder = StateGraph(IncidentState)
    builder.add_node("prefetch", prefetch_node)
    builder.add_node("agent", agent_node)
    builder.add_node("tools", tools_node)
    builder.add_node("diagnose", diagnose_node)
    builder.add_edge(START, "prefetch")
    builder.add_edge("prefetch", "agent")
    builder.add_conditional_edges("agent", route_after_agent, {"tools": "tools", "diagnose": "diagnose", END: END})
    builder.add_conditional_edges("tools", route_after_tools, {"agent": "agent", "diagnose": "diagnose", END: END})
    builder.add_edge("diagnose", END)
    return builder.compile(checkpointer=checkpointer) if checkpointer is not None else builder.compile()


def SERVICE_ORDER() -> list[str]:
    return list(incident_data.SERVICES.keys())


SERVICE_ORDER_TEXT = "、".join(SERVICE_ORDER())


def _detect_service(message: str) -> str | None:
    lowered = message.lower()
    for name, meta in incident_data.SERVICES.items():
        if name in lowered or meta["title"].lower() in lowered:
            return name
    return None


def _record_incident_log(
    settings: Settings,
    provider: EmbeddingProvider,
    actor: str,
    message: str,
    result: dict,
) -> None:
    diagnosis = result.get("diagnosis") or {}
    meta = {
        "service": result.get("service"),
        "severity": result.get("severity"),
        "evidence_count": len(result.get("evidence") or []),
        "hypotheses": len(diagnosis.get("hypotheses") or []),
        "dropped_ungrounded": int(result.get("dropped_ungrounded") or 0),
        "tools": [entry.get("tool") for entry in (result.get("tool_trace") or [])],
        "llm_calls": int(result.get("llm_calls") or 0),
        "incident_prompt_version": INCIDENT_PROMPT_VERSION,
        "incident_diagnosis_prompt_version": INCIDENT_DIAGNOSIS_PROMPT_VERSION,
        "thread_id": result.get("thread_id"),
    }
    log_info = observability.record_query(
        settings,
        kind="incident",
        actor=actor,
        question=message,
        mode=result.get("mode"),
        status=result.get("status"),
        model=result.get("model"),
        embedding_model=provider.model,
        latency_ms=result.get("latency_ms", 0.0),
        retrieval_ms=None,
        generation_ms=None,
        input_tokens=result.get("input_tokens", 0),
        output_tokens=result.get("output_tokens", 0),
        steps=int(result.get("steps") or 0),
        tool_calls=int(result.get("tool_calls_used") or 0),
        citations_count=len(result.get("citations") or []),
        warning=result.get("warning"),
        meta=meta,
    )
    result.update(log_info)


def _offline_triage(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    message: str,
    reason: str,
    *,
    actor: str,
    user: dict | None,
    acl: dict,
    citations: list[dict],
    evidence: list[dict],
    thread_id: str | None,
    scenario: str = "none",
) -> dict:
    """Deterministic fallback when no LLM is configured or the budget is exhausted."""
    started = time.perf_counter()
    service = _detect_service(message)
    trace: list[dict] = []
    new_evidence = list(evidence)
    new_citations = list(citations)
    pending = None
    if not service:
        answer = (
            f"{reason}\n未配置/不可用 LLM 时使用本地规则初筛：请在问题中明确服务名，例如 "
            f"{SERVICE_ORDER_TEXT}。系统会直接列出该服务的健康指标、异常日志、最近变更与 Runbook。"
        )
        diagnosis = None
        status = "needs_service"
    else:
        health = telemetry.get_service_health(settings, service, 15, scenario=scenario)
        anomalies = health.get("anomalies") or []
        summary = "；".join(anomalies) if anomalies else "指标在正常范围，未检测到异常"
        ev_id = _add_evidence(
            new_evidence,
            kind="metrics",
            tool="get_service_health",
            title=f"{service} 健康指标（近 15 分钟）",
            summary=summary,
            data=health,
            service=service,
        )
        trace.append(
            {
                "tool": "get_service_health",
                "status": "ok",
                "args": {"service": service, "window_minutes": 15},
                "evidence_id": ev_id,
                "anomalies": len(anomalies),
            }
        )
        logs = telemetry.get_logs(settings, service, window_minutes=15, limit=8, scenario=scenario)
        if logs.get("logs"):
            log_summary = f"命中 {logs['matched']} 条日志；" + "；".join(
                f"[{item['level']}] {item['message'][:80]}" for item in logs["logs"][:2]
            )
            ev_log = _add_evidence(
                new_evidence,
                kind="logs",
                tool="query_logs",
                title=f"{service} 日志（近 15 分钟）",
                summary=log_summary,
                data=logs,
                service=service,
            )
            trace.append(
                {"tool": "query_logs", "status": "ok", "args": {"service": service, "window_minutes": 15}, "matched": logs["matched"], "evidence_id": ev_log}
            )
        else:
            trace.append({"tool": "query_logs", "status": "ok", "args": {"service": service, "window_minutes": 15}, "matched": 0})
        changes = telemetry.get_recent_changes(settings, service, 240, scenario=scenario)
        if changes.get("changes"):
            change_summary = f"窗口内 {len(changes['changes'])} 条变更；" + "；".join(
                f"{item['change_id']} {item['title']}" for item in changes["changes"][:3]
            )
            ev_chg = _add_evidence(
                new_evidence,
                kind="changes",
                tool="get_recent_changes",
                title=f"{service} 最近变更（近 240 分钟）",
                summary=change_summary,
                data=changes,
                service=service,
            )
            trace.append(
                {"tool": "get_recent_changes", "status": "ok", "args": {"service": service, "window_minutes": 240}, "changes": len(changes["changes"]), "evidence_id": ev_chg}
            )
        try:
            content, added, tool_warning = _execute_search_knowledge(
                settings,
                provider,
                vector_store,
                f"{service} 故障排查 Runbook 变更回滚",
                new_evidence,
                new_citations,
                acl,
            )
            if added:
                trace.append({"tool": "search_knowledge", "status": "ok", "args": {"query": f"{service} 故障排查 Runbook"}, "citations": added})
            else:
                trace.append({"tool": "search_knowledge", "status": "ok", "args": {"query": f"{service} 故障排查 Runbook"}, "citations": 0})
        except Exception:  # noqa: BLE001 - retrieval failure must not break offline triage
            pass
        diagnosis = {
            "summary": f"离线规则初筛：{summary}",
            "severity": None,
            "affected_service": service,
            "hypotheses": [],
            "recommended_actions": [
                {
                    "action": "人工查看本页证据（指标、日志、变更）并按 Runbook 判断根因；配置 LLM 后可生成根因假设。",
                    "risk": "low",
                    "requires_approval": False,
                    "rationale": "当前为无 LLM 的离线初筛模式，系统不推断根因。",
                }
            ],
            "missing_info": [reason],
        }
        status = "offline_triage"
        answer = format_diagnosis_answer(diagnosis, warning=reason)
    elapsed = round((time.perf_counter() - started) * 1000, 1)
    return {
        "question": message,
        "answer": answer,
        "mode": "incident_offline_triage",
        "status": status,
        "model": None,
        "service": service,
        "scenario": scenario,
        "severity": None,
        "summary": (diagnosis or {}).get("summary") if diagnosis else "",
        "diagnosis": diagnosis,
        "evidence": new_evidence,
        "citations": new_citations,
        "tool_trace": trace,
        "tool_calls_used": len(trace),
        "steps": 0,
        "llm_calls": 0,
        "pending_confirmation": pending,
        "dropped_ungrounded": 0,
        "warning": reason,
        "latency_ms": elapsed,
        "input_tokens": 0,
        "output_tokens": 0,
        "thread_id": thread_id,
        "incident": True,
    }


def _load_thread(
    settings: Settings, thread_id: str | None, actor: str
) -> tuple[list[dict], list[dict], list[dict]]:
    if thread_id:
        existing = store.get_thread(settings.db_path, thread_id)
        if existing:
            if existing["actor"] != actor:
                raise PermissionError("不能访问他人的会话")
            messages = list(existing["messages"])
            if not messages or messages[0].get("role") != "system":
                messages = [{"role": "system", "content": build_system_prompt()}] + messages
            return messages, list(existing["citations"]), list(existing.get("evidence") or [])
        # P0-3 fallback: rebuild from the durable LangGraph checkpoint.
        values = checkpointing.load_checkpoint_values(settings, actor, thread_id)
        if values and isinstance(values.get("messages"), list) and values["messages"]:
            messages = list(values["messages"])
            if not messages or messages[0].get("role") != "system":
                messages = [{"role": "system", "content": build_system_prompt()}] + messages
            return messages, list(values.get("citations") or []), list(values.get("evidence") or [])
    return [{"role": "system", "content": build_system_prompt()}], [], []


def _trim_messages(messages: list[dict], max_turns: int = 4) -> list[dict]:
    if not messages:
        return []
    system = [messages[0]] if messages[0].get("role") == "system" else []
    rest = messages[1:] if system else messages
    turns: list[list[dict]] = []
    current: list[dict] = []
    for item in rest:
        if item.get("role") == "user" and current:
            turns.append(current)
            current = [item]
        else:
            current.append(item)
    if current:
        turns.append(current)
    kept = turns[-max_turns:] if max_turns > 0 else turns
    return system + [item for turn in kept for item in turn]


def _auto_pending_ticket(
    settings: Settings,
    *,
    actor: str,
    thread_id: str | None,
    message: str,
    diagnosis: dict,
    evidence: list[dict],
) -> dict:
    """Deterministic fallback: when the user explicitly asks to open a ticket and
    the LLM forgot to call create_ticket, propose one from the validated diagnosis.
    Still requires approver/admin confirmation before anything is written."""
    service = diagnosis.get("affected_service") or _detect_service(message) or "未定服务"
    summary = str(diagnosis.get("summary") or "故障排查待确认").strip().replace("\n", " ")
    hypotheses = diagnosis.get("hypotheses") or []
    headline = str((hypotheses[0].get("cause") if hypotheses else "") or summary).strip().replace("\n", " ")
    title = f"[故障] {service}：{headline[:64]}"[:120]
    lines = ["自动生成的故障工单草稿（需人工确认）。", f"原始问题：{message[:300]}", f"摘要：{summary}"]
    if hypotheses:
        lines.append("根因假设：")
        for index, item in enumerate(hypotheses[:3], start=1):
            ids = "、".join(item.get("evidence_ids") or [])
            lines.append(f"{index}. {item.get('cause')}（置信度 {item.get('confidence')}，证据：{ids}）")
    if evidence:
        lines.append("关键证据：")
        for item in evidence[:8]:
            lines.append(f"- [{item.get('id')}] {item.get('title')}：{item.get('summary')}")
    actions = diagnosis.get("recommended_actions") or []
    if actions:
        lines.append("建议处置（未执行）：")
        for item in actions[:4]:
            lines.append(f"- {item.get('action')}（风险 {item.get('risk')}）")
    description = "\n".join(lines)[:1950]
    priority = diagnosis.get("severity") or _priority_from_text(message) or "P2"
    if priority not in {"P1", "P2", "P3"}:
        priority = "P2"
    args = {"title": title, "description": description, "priority": priority, "department": "engineering"}
    pending_action = store.create_pending_action(
        settings.db_path,
        tool="create_ticket",
        args=args,
        actor=actor,
        ttl_seconds=settings.pending_ttl_seconds,
        thread_id=thread_id,
        tool_call_id="auto_diagnosis_ticket",
    )
    store.audit(
        settings.db_path,
        actor,
        "propose_create_ticket",
        {"confirmation_id": pending_action["id"], "args": args, "source": "incident_auto"},
        "pending_confirmation",
    )
    return {
        "id": pending_action["id"],
        "tool": "create_ticket",
        "args": args,
        "actor": actor,
        "expires_at": pending_action["expires_at"],
        "summary": f"创建工单「{args['title']}」（优先级 {args['priority']}）",
    }


def run_incident(
    settings: Settings,
    provider: EmbeddingProvider,
    vector_store: QdrantVectorStore,
    message: str,
    *,
    actor: str = "demo-user",
    user: dict | None = None,
    thread_id: str | None = None,
    scenario: str | None = None,
    chat_fn: ChatFn | None = None,
    diagnose_fn: DiagnoseFn | None = None,
    force_offline: bool = False,
) -> dict:
    started = time.perf_counter()
    message = (message or "").strip()

    def elapsed() -> float:
        return round((time.perf_counter() - started) * 1000, 1)

    if user and not security.is_anonymous(user):
        actor = str(user.get("username") or actor)[:60]
    else:
        actor = (actor or "demo-user").strip()[:60] or "demo-user"
    acl = security.user_acl(user)

    explicit_scenario = str(scenario).strip().lower() if scenario is not None else ""
    resolved_scenario = "none"
    if explicit_scenario:
        resolved_scenario = incident_data.normalize_scenario(explicit_scenario)
    else:
        mentioned = _detect_service(message)
        if mentioned:
            resolved_scenario = incident_data.normalize_scenario(mentioned)
        else:
            previous_run = (
                store.get_latest_incident_run_for_thread(settings.db_path, thread_id)
                if thread_id
                else None
            )
            if previous_run and previous_run.get("scenario"):
                resolved_scenario = incident_data.normalize_scenario(previous_run["scenario"])
            else:
                resolved_scenario = incident_data.normalize_scenario(settings.incident_default_scenario)

    def finish(result: dict) -> dict:
        result.setdefault("thread_id", thread_id)
        result.setdefault("incident", True)
        result["run_id"] = f"inc_{uuid.uuid4().hex[:12]}"
        result.setdefault("service", result.get("service") or (result.get("diagnosis") or {}).get("affected_service"))
        result.setdefault("scenario", resolved_scenario)
        diagnosis = result.get("diagnosis") or {}
        result.setdefault("severity", diagnosis.get("severity"))
        result.setdefault("summary", diagnosis.get("summary") or "")
        result.setdefault("evidence", [])
        result.setdefault("tool_trace", [])
        result.setdefault("citations", [])
        result.setdefault("dropped_ungrounded", 0)
        result.setdefault("dropped_speculative", int(diagnosis.get("speculative_dropped") or 0))
        result.setdefault("pending_confirmation", None)
        result.setdefault("warning", None)
        result.setdefault("latency_ms", elapsed())
        result.setdefault("input_tokens", 0)
        result.setdefault("output_tokens", 0)
        result.setdefault("steps", 0)
        result.setdefault("tool_calls_used", 0)
        result.setdefault("llm_calls", 0)
        result.setdefault("prompt_version", INCIDENT_PROMPT_VERSION)
        try:
            store.insert_incident_run(
                settings.db_path,
                {
                    **result,
                    "id": result["run_id"],
                    "thread_id": thread_id,
                    "actor": actor,
                    "question": message,
                    "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                },
            )
        except Exception:  # noqa: BLE001 - do not fail the request if log persistence fails
            pass
        try:
            store.audit(
                settings.db_path,
                actor,
                "incident_chat",
                {
                    "message": message[:200],
                    "status": result.get("status"),
                    "service": result.get("service"),
                    "evidence": len(result.get("evidence") or []),
                    "hypotheses": len(diagnosis.get("hypotheses") or []),
                    "dropped_ungrounded": result.get("dropped_ungrounded", 0),
                    "run_id": result["run_id"],
                    "thread_id": thread_id,
                },
                str(result.get("status") or "unknown"),
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            _record_incident_log(settings, provider, actor, message, result)
        except Exception:  # noqa: BLE001
            pass
        return result

    blocked_reason = screen_question(message)
    if blocked_reason:
        result = {
            "question": message,
            "answer": "请求包含疑似提示词注入或越权指令，已被安全策略拦截，请改为正常提问。",
            "mode": "blocked",
            "status": "blocked",
            "model": None,
            "service": None,
            "severity": None,
            "summary": "",
            "diagnosis": None,
            "evidence": [],
            "citations": [],
            "tool_trace": [],
            "tool_calls_used": 0,
            "steps": 0,
            "llm_calls": 0,
            "pending_confirmation": None,
            "dropped_ungrounded": 0,
            "warning": f"安全策略拦截：{blocked_reason}",
            "latency_ms": elapsed(),
            "input_tokens": 0,
            "output_tokens": 0,
        }
        try:
            store.audit(
                settings.db_path,
                actor,
                "input_blocked",
                {"message": message[:200], "reason": blocked_reason, "channel": "incident"},
                "blocked",
            )
        except Exception:  # noqa: BLE001
            pass
        return finish(result)

    messages, citations, evidence = _load_thread(settings, thread_id, actor)
    messages.append({"role": "user", "content": message})
    budget = observability.budget_status(settings)

    if force_offline or (chat_fn is None and (not settings.llm_enabled or budget["exceeded"])):
        reason = (
            "未配置 LLM，故障助手已使用离线规则初筛（不生成根因假设）。"
            if not settings.llm_enabled
            else f"已达到{settings_budget_label(budget)}，故障助手已使用离线规则初筛（不生成根因假设）。"
        )
        result = _offline_triage(
            settings,
            provider,
            vector_store,
            message,
            reason,
            actor=actor,
            user=user,
            acl=acl,
            citations=citations,
            evidence=evidence,
            thread_id=thread_id,
            scenario=resolved_scenario,
        )
        messages.append({"role": "assistant", "content": result["answer"]})
        if thread_id:
            store.save_thread(
                settings.db_path,
                thread_id=thread_id,
                actor=actor,
                messages=_trim_messages(messages),
                citations=result["citations"],
                evidence=result["evidence"],
                status=result["status"],
            )
        return finish(result)

    chat = chat_fn or (lambda msgs: call_llm_with_tools(settings, msgs, INCIDENT_TOOL_SCHEMAS))
    diagnose = diagnose_fn or (lambda ctx: _diagnose_with_llm(settings, ctx))
    prefetch_target = None
    if chat_fn is None and not evidence:
        mentioned_service = _detect_service(message)
        if mentioned_service:
            prefetch_target = mentioned_service
        elif resolved_scenario in incident_data.SERVICES:
            prefetch_target = resolved_scenario
    checkpointer = checkpointing.get_checkpointer(settings) if thread_id else None
    graph = build_incident_graph(
        settings,
        provider,
        vector_store,
        actor,
        message,
        chat_fn=chat,
        diagnose_fn=diagnose,
        scenario=resolved_scenario,
        prefetch_service=prefetch_target,
        acl=acl,
        user=user,
        thread_id=thread_id,
        checkpointer=checkpointer,
    )
    graph_config: dict = {"recursion_limit": settings.agent_max_steps * 3 + 12}
    if checkpointer is not None:
        graph_config = checkpointing.checkpoint_config(
            settings, actor, thread_id or "", recursion_limit=settings.agent_max_steps * 3 + 12
        )
    initial: IncidentState = {
        "messages": messages,
        "steps": 0,
        "tool_calls_used": 0,
        "citations": citations,
        "evidence": evidence,
        "tool_trace": [],
        "pending": None,
        "diagnosis": None,
        "dropped_ungrounded": 0,
        "answer": "",
        "status": "running",
        "warning": None,
        "input_tokens": 0,
        "output_tokens": 0,
        "llm_calls": 0,
    }
    try:
        if checkpointer is not None:
            final_state = graph.invoke(initial, config=graph_config, durability="sync")
        else:
            final_state = graph.invoke(initial, config=graph_config)
    except Exception as exc:  # noqa: BLE001 - degrade to offline evidence triage
        reason = f"故障助手执行失败，已降级为离线规则初筛：{type(exc).__name__}: {str(exc)[:140]}"
        result = _offline_triage(
            settings,
            provider,
            vector_store,
            message,
            reason,
            actor=actor,
            user=user,
            acl=acl,
            citations=citations,
            evidence=evidence,
            thread_id=thread_id,
            scenario=resolved_scenario,
        )
        messages.append({"role": "assistant", "content": result["answer"]})
        if thread_id:
            store.save_thread(
                settings.db_path,
                thread_id=thread_id,
                actor=actor,
                messages=_trim_messages(messages),
                citations=result["citations"],
                evidence=result["evidence"],
                status=result["status"],
            )
        return finish(result)

    status = final_state.get("status") or "answered"
    pending = final_state.get("pending")
    diagnosis = final_state.get("diagnosis")
    if status == "pending_confirmation" and pending is None:
        status = "error"
    trace = list(final_state.get("tool_trace", []))
    answer = final_state.get("answer") or ""
    final_messages = final_state.get("messages") or messages
    final_citations = final_state.get("citations") or citations
    final_evidence = final_state.get("evidence") or evidence
    if pending is None and diagnosis and wants_ticket(message) and status in {"diagnosed", "ungrounded", "answered"}:
        pending = _auto_pending_ticket(
            settings,
            actor=actor,
            thread_id=thread_id,
            message=message,
            diagnosis=diagnosis,
            evidence=final_evidence,
        )
        status = "pending_confirmation"
        args = pending["args"]
        answer = (answer.rstrip() + f"\n\n已生成待确认工单「{args['title']}」（优先级 {args['priority']}），需审批人确认后才会写入。").strip()
        trace.append(
            {
                "tool": "create_ticket",
                "status": "pending_confirmation",
                "args": args,
                "confirmation_id": pending["id"],
                "source": "auto_from_diagnosis",
            }
        )
    if not answer:
        answer = "没有生成有效回答，请补充现象或重试。"
    result = {
        "question": message,
        "answer": answer,
        "mode": "incident_llm",
        "status": status,
        "model": settings.llm_model,
        "service": (diagnosis or {}).get("affected_service") or _detect_service(message),
        "scenario": resolved_scenario,
        "severity": (diagnosis or {}).get("severity"),
        "summary": (diagnosis or {}).get("summary") or "",
        "diagnosis": diagnosis,
        "evidence": final_evidence,
        "citations": final_citations,
        "tool_trace": trace,
        "tool_calls_used": final_state.get("tool_calls_used", 0),
        "steps": final_state.get("steps", 0),
        "llm_calls": int(final_state.get("llm_calls", 0)),
        "pending_confirmation": pending,
        "dropped_ungrounded": int(final_state.get("dropped_ungrounded", 0)),
        "dropped_speculative": int((diagnosis or {}).get("speculative_dropped") or 0),
        "warning": final_state.get("warning"),
        "latency_ms": elapsed(),
        "input_tokens": int(final_state.get("input_tokens", 0)),
        "output_tokens": int(final_state.get("output_tokens", 0)),
        "thread_id": thread_id,
    }
    if thread_id:
        store.save_thread(
            settings.db_path,
            thread_id=thread_id,
            actor=actor,
            messages=_trim_messages(final_messages),
            citations=final_citations,
            evidence=final_evidence,
            pending_id=(pending or {}).get("id"),
            status=status,
        )
    return finish(result)


def build_postmortem(run: dict) -> str:
    """Render a Markdown postmortem draft from a persisted incident run."""
    diagnosis = run.get("diagnosis") or {}
    evidence = run.get("evidence") or []
    lines: list[str] = [
        "# 故障复盘草稿（Incident Postmortem Draft）",
        "",
        f"- 运行 ID：`{run.get('id')}`",
        f"- 时间（UTC）：{run.get('created_at')}",
        f"- 记录人：{run.get('actor')}",
        f"- 受影响服务：{run.get('service') or diagnosis.get('affected_service') or '未确定'}",
        f"- 建议优先级：{run.get('severity') or diagnosis.get('severity') or '未定级'}",
        f"- 状态：{run.get('status')}",
        f"- 原始问题：{run.get('question')}",
        "",
        "> 本复盘草稿由 AI 故障助手基于工具证据自动整理，仅作辅助；根因与改进项必须由值班工程师/负责人确认，不构成最终事故定论。",
        "",
        "## 1. 摘要",
        "",
        str(diagnosis.get("summary") or run.get("summary") or "（无摘要）"),
        "",
        "## 2. 根因假设与证据",
        "",
    ]
    hypotheses = diagnosis.get("hypotheses") or []
    if not hypotheses:
        lines.append("当前没有通过证据校验的根因假设，请人工补充排查结论。")
    for index, item in enumerate(hypotheses, start=1):
        ids = "、".join(item.get("evidence_ids") or [])
        lines.append(f"### 假设 {index}：{item.get('cause')}（置信度 {float(item.get('confidence') or 0):.2f}）")
        lines.append("")
        lines.append(f"- 证据编号：{ids}")
        if item.get("reasoning"):
            lines.append(f"- 依据：{item.get('reasoning')}")
        if item.get("check"):
            lines.append(f"- 下一步验证：{item.get('check')}")
        lines.append("")
    lines.extend(["## 3. 证据清单", ""])
    if not evidence:
        lines.append("（无）")
    for item in evidence:
        lines.append(f"- **[{item.get('id')}] {item.get('title')}**（{item.get('type')}）：{item.get('summary')}")
    lines.extend(["", "## 4. 建议处置（未执行）", ""])
    actions = diagnosis.get("recommended_actions") or []
    if not actions:
        lines.append("（无）")
    for item in actions:
        approval = "需人工审批" if item.get("requires_approval") else "无需审批（仅人工执行）"
        rationale = f" —— {item.get('rationale')}" if item.get("rationale") else ""
        lines.append(f"- {item.get('action')}（风险：{item.get('risk')}；{approval}）{rationale}")
    lines.extend(["", "## 5. 待补充信息", ""])
    missing = diagnosis.get("missing_info") or []
    if not missing:
        lines.append("（无）")
    for item in missing:
        lines.append(f"- {item}")
    tools = [entry.get("tool") for entry in (run.get("tool_trace") or []) if entry.get("tool")]
    lines.extend(
        [
            "",
            "## 6. 排查过程（工具调用轨迹）",
            "",
            f"- 工具调用序列：{' → '.join(tools) if tools else '（无）'}",
            f"- 步数：{run.get('steps', 0)}；工具次数：{run.get('tool_calls_used', 0)}；tokens：{run.get('input_tokens', 0)}→{run.get('output_tokens', 0)}；耗时：{run.get('latency_ms', 0)} ms",
            "",
            "## 7. 待人工补充",
            "",
            "- 实际开始/发现时间、恢复时间与影响范围（用户数/订单数/金额）：待填写",
            "- 最终确认根因：待填写",
            "- 改进项、负责人、截止日期：待填写",
            "",
        ]
    )
    return "\n".join(lines)
