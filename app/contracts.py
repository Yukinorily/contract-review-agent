"""Contract review module (v0.6): clause parsing, playbook checks, grounded LLM review.

Design goals (MVP, Chinese procurement/service contracts, party-A stance):
- clause-level inventory with character offsets so every finding can quote the contract verbatim;
- deterministic structural checks (missing required clauses) independent of the LLM;
- regex heuristics for a few clear high-risk patterns (large prepayment, foreign forum, unlimited liability);
- optional LLM review guided by a versioned JSON playbook; every LLM finding must carry a quote
  that is verified verbatim against the contract, otherwise it is dropped;
- human reviewer decisions (pending / accepted / rejected) and a Markdown review report.

This is drafting assistance, not legal advice.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from . import observability, store
from .config import Settings
from .parsers import SUPPORTED_EXTENSIONS, parse_document
from .prompts import CONTRACT_REVIEW_PROMPT, CONTRACT_REVIEW_PROMPT_VERSION

PLAYBOOKS_DIR = Path(__file__).resolve().parent.parent / "playbooks"
STANCES = {"party_a": "甲方视角", "party_b": "乙方视角"}
DEFAULT_CONTRACT_TYPE = "purchase_service"
SEVERITIES = ("high", "medium", "low")
SEVERITY_LABELS = {"high": "高风险", "medium": "中风险", "low": "低风险/提示"}
DISCLAIMER = "本报告由 AI 辅助初审生成，仅用于内部初审与谈判准备，不构成法律意见；签署前必须由法务/执业律师复核。"

_WS_RE = re.compile(r"\s+")
_CLAUSE_HEADING_RE = re.compile(r"^(第[一二三四五六七八九十百千零〇两\d]+条)(?:\s|[:：、.．]|$)")
_ATTACHMENT_HEADING_RE = re.compile(r"^(附件[一二三四五六七八九十\d]+)(?:\s|[:：、.．]|$)")
_NUMBERED_HEADING_RE = re.compile(r"^(\d{1,2})[.、．]\s+\S")


# --------------------------------------------------------------------- playbook
def list_available_contract_types() -> list[dict]:
    items = []
    if not PLAYBOOKS_DIR.exists():
        return items
    for path in sorted(PLAYBOOKS_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        items.append(
            {
                "contract_type": data.get("contract_type") or path.stem,
                "title": data.get("title") or path.stem,
                "version": data.get("version") or "",
                "rule_count": len(data.get("rules") or []),
            }
        )
    return items


def load_playbook(contract_type: str) -> dict:
    contract_type = (contract_type or "").strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{2,40}", contract_type):
        raise ValueError("合同类型不合法")
    path = PLAYBOOKS_DIR / f"{contract_type}.json"
    if not path.exists():
        available = ", ".join(item["contract_type"] for item in list_available_contract_types())
        raise ValueError(f"未知合同类型：{contract_type}（可用：{available}）")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"审查规则库 JSON 解析失败：{path.name}") from exc
    if not isinstance(data.get("rules"), list) or not data["rules"]:
        raise ValueError(f"审查规则库为空：{path.name}")
    seen: set[str] = set()
    for rule in data["rules"]:
        rule_id = str(rule.get("id") or "").strip()
        if not rule_id or rule_id in seen:
            raise ValueError(f"审查规则库存在缺失或重复的规则 ID：{rule_id!r}")
        seen.add(rule_id)
    data["contract_type"] = data.get("contract_type") or contract_type
    return data


# --------------------------------------------------------------- clause parsing
def _normalize(text: str) -> str:
    return _WS_RE.sub("", text or "")


def _normalize_with_map(text: str) -> tuple[str, list[int]]:
    chars: list[str] = []
    positions: list[int] = []
    for index, char in enumerate(text or ""):
        if not char.isspace():
            chars.append(char)
            positions.append(index)
    return "".join(chars), positions


def locate_quote(text: str, quote: str) -> str | None:
    """Return the verbatim slice of ``text`` matching ``quote`` (whitespace-insensitive).

    The returned string is always an exact substring of ``text`` — never the
    model-provided string — so stored quotes can be verified against the source.
    """
    quote = (quote or "").strip()
    if not quote:
        return None
    normalized_quote = _normalize(quote)
    if not normalized_quote:
        return None
    normalized_text, positions = _normalize_with_map(text)
    index = normalized_text.find(normalized_quote)
    if index < 0:
        return None
    start = positions[index]
    end = positions[index + len(normalized_quote) - 1] + 1
    return text[start:end]


def _line_candidates(full_text: str, matchers) -> list[dict]:
    matches: list[dict] = []
    position = 0
    for raw_line in full_text.splitlines(keepends=True):
        line_start = position
        position += len(raw_line)
        stripped = raw_line.rstrip("\r\n").strip()
        if not stripped:
            continue
        candidate = re.sub(r"^[\s#>*_`]+", "", stripped).replace("**", "").strip()
        for label, regex in matchers:
            found = regex.match(candidate)
            if found:
                matches.append(
                    {
                        "clause_id": found.group(1).strip(),
                        "heading": candidate[:120],
                        "line_start": line_start,
                        "kind": label,
                    }
                )
                break
    return matches


def segment_clauses(pages: list) -> tuple[str, list[dict], str]:
    """Build full text + clause list from parsed pages.

    Recognises ``第X条`` / ``附件X`` headings (including Markdown-prefixed lines);
    if none exist, falls back to top-level ``1.`` headings, then to one whole-text
    clause (``parse_mode`` tells callers which happened).
    """
    chunks: list[str] = []
    spans: list[tuple[int, int, int | None]] = []
    cursor = 0
    for page in pages:
        text = (getattr(page, "text", "") or "").strip()
        if not text:
            continue
        if chunks:
            cursor += 2
        start = cursor
        chunks.append(text)
        cursor += len(text)
        spans.append((start, start + len(text), getattr(page, "page", None)))
    full_text = "\n\n".join(chunks)
    if not full_text.strip():
        raise ValueError("未从合同中解析出文本")

    def page_for(offset: int) -> int | None:
        for start, end, page_no in spans:
            if start <= offset < end:
                return page_no
        return spans[-1][2] if spans else None

    matchers = [("clause", _CLAUSE_HEADING_RE), ("attachment", _ATTACHMENT_HEADING_RE)]
    headings = _line_candidates(full_text, matchers)
    parse_mode = "clause"
    if not headings:
        headings = _line_candidates(full_text, [("numbered", _NUMBERED_HEADING_RE)])
        parse_mode = "numbered"
    if not headings:
        content = full_text.strip()
        lead = len(full_text) - len(full_text.lstrip())
        return (
            full_text,
            [
                {
                    "clause_id": "全文",
                    "idx": 0,
                    "heading": "全文（未识别到条款编号）",
                    "content": content,
                    "page": page_for(lead),
                    "char_start": lead,
                    "char_end": lead + len(content),
                }
            ],
            "whole_text",
        )

    clauses: list[dict] = []
    first_start = headings[0]["line_start"]
    preamble_raw = full_text[:first_start]
    if preamble_raw.strip():
        lead = len(preamble_raw) - len(preamble_raw.lstrip())
        stripped = preamble_raw.strip()
        clauses.append(
            {
                "clause_id": "首部",
                "idx": 0,
                "heading": "合同首部 / 当事人",
                "content": stripped,
                "page": page_for(lead),
                "char_start": lead,
                "char_end": lead + len(stripped),
            }
        )
    for index, heading in enumerate(headings):
        start = heading["line_start"]
        end = headings[index + 1]["line_start"] if index + 1 < len(headings) else len(full_text)
        raw = full_text[start:end]
        lead = len(raw) - len(raw.lstrip())
        content = raw.strip()
        clause = {
            "clause_id": heading["clause_id"],
            "idx": len(clauses),
            "heading": heading["heading"],
            "content": content,
            "page": page_for(start + lead),
            "char_start": start + lead,
            "char_end": start + lead + len(content),
        }
        clauses.append(clause)
    return full_text, clauses, parse_mode


# ------------------------------------------------------------- deterministic checks
def _rule_presence_missing(rule: dict, full_lower: str) -> list[str]:
    if not rule.get("required"):
        return []
    if rule.get("presence_all"):
        tokens = [str(token) for token in rule["presence_all"]]
        return [token for token in tokens if token.lower() not in full_lower]
    if rule.get("presence_any"):
        tokens = [str(token) for token in rule["presence_any"]]
        if any(token.lower() in full_lower for token in tokens):
            return []
        return tokens
    return []


def deterministic_missing_findings(clauses: list[dict], playbook: dict) -> list[dict]:
    full_lower = "".join(_normalize(clause["content"]) for clause in clauses).lower()
    findings: list[dict] = []
    for rule in playbook.get("rules") or []:
        missing = _rule_presence_missing(rule, full_lower)
        if not missing:
            continue
        tokens = " / ".join(missing[:4])
        findings.append(
            {
                "rule_id": rule["id"],
                "rule_title": rule.get("title") or rule["id"],
                "severity": rule.get("missing_severity") or rule.get("severity") or "medium",
                "category": "missing",
                "clause_id": None,
                "heading": None,
                "quote": "",
                "issue": f"合同全文未发现「{rule.get('title') or rule['id']}」相关条款（缺少关键词：{tokens}）。",
                "suggestion": rule.get("suggested_fix") or rule.get("guidance") or "补充相应条款。",
                "confidence": 0.9,
                "source": "deterministic",
                "meta": {"missing_keywords": missing, "basis": rule.get("guidance")},
            }
        )
    return findings


def heuristic_findings(clauses: list[dict], playbook: dict) -> list[dict]:
    rules = {rule["id"]: rule for rule in playbook.get("rules") or []}
    findings: list[dict] = []
    for heuristic in playbook.get("heuristics") or []:
        rule = rules.get(heuristic.get("rule_id") or "")
        if not rule:
            continue
        try:
            pattern = re.compile(heuristic["pattern"], re.IGNORECASE)
        except (KeyError, re.error):
            continue
        for clause in clauses:
            for match in pattern.finditer(clause.get("content") or ""):
                if heuristic.get("threshold_percent") is not None:
                    group_index = int(heuristic.get("number_group") or 1)
                    try:
                        value = float(match.group(group_index))
                    except (IndexError, TypeError, ValueError):
                        continue
                    if value <= float(heuristic["threshold_percent"]):
                        continue
                quote = locate_quote(clause["content"], match.group(0)) or match.group(0).strip()
                rendered = match.group(0).strip()[:120]
                findings.append(
                    {
                        "rule_id": rule["id"],
                        "rule_title": rule.get("title") or rule["id"],
                        "severity": heuristic.get("severity") or rule.get("severity") or "medium",
                        "category": rule.get("category") or "heuristic",
                        "clause_id": clause["clause_id"],
                        "heading": clause.get("heading"),
                        "quote": quote,
                        "issue": str(heuristic.get("issue") or "命中风险模式：{match}").format(match=rendered),
                        "suggestion": heuristic.get("suggestion") or rule.get("suggested_fix") or "",
                        "confidence": float(heuristic.get("confidence") or 0.8),
                        "source": "heuristic",
                        "meta": {"heuristic_id": heuristic.get("id"), "basis": rule.get("guidance")},
                    }
                )
    return findings


def resolve_quote(
    clauses: list[dict], clause_id: str | None, quote: str
) -> tuple[dict, str] | None:
    quote = (quote or "").strip()
    if not quote:
        return None
    target_id = (clause_id or "").strip()
    ordered = sorted(
        clauses, key=lambda clause: (0 if clause["clause_id"] == target_id else 1, int(clause["idx"]))
    )
    for clause in ordered:
        exact = locate_quote(clause.get("content") or "", quote)
        if exact is not None:
            return clause, exact
    return None


# ------------------------------------------------------------------- LLM call
def _build_user_content(playbook: dict, contract: dict, clauses: list[dict], stance: str, max_chars: int) -> tuple[str, int, int, bool]:
    compact_rules = [
        {
            "id": rule["id"],
            "title": rule.get("title"),
            "required": bool(rule.get("required")),
            "severity": rule.get("severity"),
            "check_points": rule.get("check_points") or [],
            "guidance": rule.get("guidance") or "",
            "suggested_fix": rule.get("suggested_fix") or "",
        }
        for rule in playbook.get("rules") or []
    ]
    selected: list[dict] = []
    used = 0
    truncated = False
    for clause in clauses:
        block = f"[{clause['clause_id']}] {clause['content']}"
        if selected and used + len(block) > max_chars:
            truncated = True
            break
        selected.append(clause)
        used += len(block) + 2
    clause_text = "\n\n".join(f"[{clause['clause_id']}] {clause['content']}" for clause in selected)
    content = (
        f"合同类型：{contract.get('contract_type')}（{playbook.get('title') or ''}）\n"
        f"审核立场：{STANCES.get(stance, stance)}\n"
        f"适用法域：{playbook.get('jurisdiction') or '中国大陆'}\n\n"
        f"【审查规则库（{playbook.get('version')}）】\n{json.dumps(compact_rules, ensure_ascii=False)}\n\n"
        f"【合同条款清单（共 {len(clauses)} 条，本次提供 {len(selected)} 条）】\n{clause_text}"
    )
    return content, len(selected), len(clauses), truncated


def call_review_llm(settings: Settings, system_prompt: str, user_content: str) -> tuple[str, dict]:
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
    return content, tokens


def parse_review_json(text: str) -> dict:
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("LLM 输出不是 JSON 对象")
    data = json.loads(cleaned[start : end + 1])
    if not isinstance(data, dict):
        raise ValueError("LLM 输出不是 JSON 对象")
    return data


def _validate_llm_findings(
    payload: dict, clauses: list[dict], playbook: dict
) -> tuple[list[dict], str, int, int]:
    rules = {rule["id"]: rule for rule in playbook.get("rules") or []}
    raw_findings = payload.get("findings")
    if raw_findings is None:
        raw_findings = []
    if not isinstance(raw_findings, list):
        raise ValueError("findings 必须是数组")
    summary = str(payload.get("summary") or "").strip()[:1000]
    accepted: list[dict] = []
    dropped_unverified = 0
    dropped_invalid = 0
    for item in raw_findings[:40]:
        if not isinstance(item, dict):
            dropped_invalid += 1
            continue
        rule_id = str(item.get("rule_id") or "").strip()
        rule = rules.get(rule_id)
        if not rule:
            dropped_invalid += 1
            continue
        quote_raw = str(item.get("quote") or "").strip()
        if not quote_raw:
            dropped_unverified += 1
            continue
        resolved = resolve_quote(clauses, str(item.get("clause_id") or ""), quote_raw)
        if resolved is None:
            dropped_unverified += 1
            continue
        clause, exact_quote = resolved
        severity = str(item.get("severity") or rule.get("severity") or "medium").strip().lower()
        if severity not in SEVERITIES:
            severity = rule.get("severity") if rule.get("severity") in SEVERITIES else "medium"
        issue = str(item.get("issue") or "").strip()
        suggestion = str(item.get("suggestion") or "").strip()
        if not issue:
            dropped_invalid += 1
            continue
        try:
            confidence = max(0.0, min(1.0, float(item.get("confidence", 0.6))))
        except (TypeError, ValueError):
            confidence = 0.6
        accepted.append(
            {
                "rule_id": rule_id,
                "rule_title": rule.get("title") or rule_id,
                "severity": severity,
                "category": rule.get("category") or "semantic",
                "clause_id": clause["clause_id"],
                "heading": clause.get("heading"),
                "quote": exact_quote,
                "issue": issue[:1000],
                "suggestion": (suggestion or rule.get("suggested_fix") or "")[:1500],
                "confidence": round(confidence, 3),
                "source": "llm",
                "meta": {
                    "basis": rule.get("guidance"),
                    "llm_clause_id": str(item.get("clause_id") or ""),
                },
            }
        )
    return accepted, summary, dropped_unverified, dropped_invalid


def _dedupe_findings(findings: list[dict]) -> list[dict]:
    seen: set[tuple] = set()
    ordered: list[dict] = []
    for item in findings:
        key = (
            item.get("rule_id"),
            item.get("clause_id") or "",
            _normalize(item.get("quote") or "")[:80],
            item.get("category") if item.get("category") == "missing" else "",
        )
        if key in seen:
            continue
        seen.add(key)
        ordered.append(item)
    severity_order = {"high": 0, "medium": 1, "low": 2}
    ordered.sort(key=lambda item: (severity_order.get(item.get("severity"), 9), item.get("rule_id") or ""))
    return ordered


# ------------------------------------------------------------------ ingest/review
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def contract_summary(contract: dict) -> dict:
    return {
        "id": contract["id"],
        "filename": contract["filename"],
        "contract_type": contract["contract_type"],
        "stance": contract["stance"],
        "department": contract["department"],
        "classification": contract["classification"],
        "uploaded_by": contract["uploaded_by"],
        "sha256": contract.get("sha256"),
        "size_bytes": contract.get("size_bytes"),
        "page_count": contract.get("page_count"),
        "clause_count": contract.get("clause_count"),
        "parse_mode": contract.get("parse_mode"),
        "created_at": contract["created_at"],
    }


def ingest_contract(
    settings: Settings,
    filename: str,
    data: bytes,
    *,
    contract_type: str = DEFAULT_CONTRACT_TYPE,
    stance: str = "party_a",
    department: str = "general",
    classification: str = "internal",
    uploaded_by: str = "system",
) -> dict:
    filename = Path(filename or "contract.txt").name
    contract_type = (contract_type or DEFAULT_CONTRACT_TYPE).strip().lower()
    stance = (stance or "party_a").strip().lower()
    if stance not in STANCES:
        raise ValueError(f"审核立场只能是 {' / '.join(STANCES)}")
    playbook = load_playbook(contract_type)
    if not data:
        raise ValueError("文件为空")
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise ValueError(f"文件超过 {settings.max_upload_mb}MB 限制")
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        raise ValueError(f"不支持的文件类型 {suffix or '(无扩展名)'}；当前支持：{', '.join(sorted(SUPPORTED_EXTENSIONS))}")
    pages = parse_document(filename, data)
    full_text, clauses, parse_mode = segment_clauses(pages)
    if not clauses:
        raise ValueError("未解析出合同条款")
    digest = hashlib_sha256(data)
    contract = {
        "id": "ct_" + uuid.uuid4().hex[:12],
        "filename": filename,
        "contract_type": contract_type,
        "stance": stance,
        "department": department,
        "classification": classification,
        "uploaded_by": (uploaded_by or "system")[:60],
        "sha256": digest,
        "size_bytes": len(data),
        "page_count": len({clause.get("page") for clause in clauses if clause.get("page") is not None}) or 1,
        "clause_count": len(clauses),
        "parse_mode": parse_mode,
        "full_text": full_text,
        "created_at": _now_iso(),
    }
    store.insert_contract(settings.db_path, contract, clauses)
    store.audit(
        settings.db_path,
        contract["uploaded_by"],
        "contract_upload",
        {
            "contract_id": contract["id"],
            "filename": filename,
            "contract_type": contract_type,
            "stance": stance,
            "clause_count": len(clauses),
            "parse_mode": parse_mode,
            "playbook_version": playbook.get("version"),
        },
        "ok",
    )
    return {"contract": contract_summary(contract), "clauses": clauses}


def hashlib_sha256(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _risk_counts(findings: list[dict]) -> dict:
    counts = {"high": 0, "medium": 0, "low": 0}
    for item in findings:
        severity = item.get("severity")
        if severity in counts:
            counts[severity] += 1
    return counts


def _decision_counts(findings: list[dict]) -> dict:
    counts = {"pending": 0, "accepted": 0, "rejected": 0}
    for item in findings:
        counts[item.get("decision") or "pending"] = counts.get(item.get("decision") or "pending", 0) + 1
    return counts


def run_contract_review(
    settings: Settings,
    contract: dict,
    *,
    actor: str = "system",
    llm_fn: Callable[[Settings, str, str], tuple[str, dict]] | None = None,
) -> dict:
    started = time.perf_counter()
    clauses = store.get_contract_clauses(settings.db_path, contract["id"])
    playbook = load_playbook(contract["contract_type"])
    stance = contract.get("stance") or "party_a"

    deterministic = deterministic_missing_findings(clauses, playbook)
    heuristic = heuristic_findings(clauses, playbook)
    missing_ids = {item["rule_id"] for item in deterministic}

    warnings: list[str] = []
    llm_findings: list[dict] = []
    summary = ""
    tokens = {"input_tokens": 0, "output_tokens": 0}
    model: str | None = None
    dropped_unverified = 0
    dropped_invalid = 0
    used_llm = False
    llm_started_at: float | None = None
    reviewed_clauses = len(clauses)
    truncated = False

    if settings.llm_enabled or llm_fn is not None:
        user_content, reviewed_clauses, total_clauses, truncated = _build_user_content(
            playbook, contract, clauses, stance, settings.contract_max_chars
        )
        if truncated:
            warnings.append(f"合同较长，本次仅审查前 {reviewed_clauses}/{total_clauses} 条条款。")
        llm_started_at = time.perf_counter()
        try:
            caller = llm_fn or call_review_llm
            raw_text, tokens = caller(settings, CONTRACT_REVIEW_PROMPT, user_content)
            payload = parse_review_json(raw_text)
            llm_findings, summary, dropped_unverified, dropped_invalid = _validate_llm_findings(
                payload, clauses, playbook
            )
            used_llm = True
            model = settings.llm_model
        except Exception as exc:  # noqa: BLE001 - keep deterministic findings
            warnings.append(
                f"LLM 审查失败，本次仅输出结构化检查结果：{type(exc).__name__}: {str(exc)[:160]}"
            )
        llm_ms = round((time.perf_counter() - llm_started_at) * 1000, 1) if llm_started_at else None
    else:
        llm_ms = None
        warnings.append("未配置 LLM：本次仅执行缺失条款检查与启发式规则，未做语义级审查。")

    findings = _dedupe_findings(deterministic + heuristic + llm_findings)
    if not summary:
        counts = _risk_counts(findings)
        summary = (
            f"结构化检查发现 {len(deterministic)} 项缺失条款、{len(heuristic)} 项启发式风险"
            + (f"；LLM 审查补充 {len(llm_findings)} 项" if used_llm else "；未执行 LLM 语义审查")
            + f"。风险分布：高 {counts['high']} / 中 {counts['medium']} / 低 {counts['low']}。"
        )
    risk_counts = _risk_counts(findings)
    status = "completed" if (used_llm or not settings.llm_enabled) else "partial"
    if llm_fn is not None and not used_llm:
        status = "partial"
    mode = "llm_plus_rules" if used_llm else "rules_only"
    warning = "；".join(warnings) if warnings else None
    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    review_id = "crv_" + uuid.uuid4().hex[:12]
    log_info = observability.record_query(
        settings,
        kind="contract_review",
        actor=actor,
        question=f"合同审查：{contract['filename']}",
        mode=mode,
        status=status,
        model=model,
        latency_ms=latency_ms,
        generation_ms=llm_ms,
        input_tokens=tokens["input_tokens"],
        output_tokens=tokens["output_tokens"],
        citations_count=len(findings),
        warning=warning,
        meta={
            "contract_id": contract["id"],
            "review_id": review_id,
            "playbook_version": playbook.get("version"),
            "prompt_version": CONTRACT_REVIEW_PROMPT_VERSION,
            "rules_total": len(playbook.get("rules") or []),
            "findings_count": len(findings),
            "risk_counts": risk_counts,
            "missing_rules": sorted(missing_ids),
            "dropped_unverified": dropped_unverified,
            "dropped_invalid": dropped_invalid,
            "reviewed_clauses": reviewed_clauses,
            "total_clauses": len(clauses),
            "truncated": truncated,
        },
    )
    review = {
        "id": review_id,
        "contract_id": contract["id"],
        "playbook_version": playbook.get("version") or "",
        "prompt_version": CONTRACT_REVIEW_PROMPT_VERSION,
        "mode": mode,
        "status": status,
        "summary": summary,
        "model": model,
        "latency_ms": latency_ms,
        "input_tokens": tokens["input_tokens"],
        "output_tokens": tokens["output_tokens"],
        "cost": log_info["cost"],
        "currency": log_info["currency"],
        "warning": warning,
        "dropped_unverified": dropped_unverified,
        "log_id": log_info["log_id"],
        "created_by": actor,
        "created_at": _now_iso(),
        "meta": log_info["meta"] if "meta" in log_info else {},
    }
    store.insert_contract_review(settings.db_path, review)
    stored_findings = []
    for item in findings:
        stored = dict(item)
        stored["review_id"] = review_id
        stored["contract_id"] = contract["id"]
        stored["decision"] = "pending"
        meta = dict(stored.get("meta") or {})
        meta["dropped_unverified"] = dropped_unverified
        meta["dropped_invalid"] = dropped_invalid
        stored["meta"] = meta
        stored_findings.append(stored)
    store.insert_contract_findings(settings.db_path, stored_findings)
    store.audit(
        settings.db_path,
        actor,
        "contract_review",
        {
            "contract_id": contract["id"],
            "review_id": review_id,
            "mode": mode,
            "status": status,
            "findings": len(stored_findings),
            "risk_counts": risk_counts,
            "dropped_unverified": dropped_unverified,
            "dropped_invalid": dropped_invalid,
        },
        status,
    )
    detail = contract_detail(settings, contract)
    return {
        "review": detail["review"],
        "findings": detail["findings"],
        "contract": detail["contract"],
        "log_id": log_info["log_id"],
        "prompt_version": log_info["prompt_version"],
        "cost": log_info["cost"],
        "currency": log_info["currency"],
        "input_tokens": log_info["input_tokens"],
        "output_tokens": log_info["output_tokens"],
    }


def contract_detail(settings: Settings, contract: dict) -> dict:
    clauses = store.get_contract_clauses(settings.db_path, contract["id"])
    review = store.get_latest_contract_review(settings.db_path, contract["id"])
    findings: list[dict] = []
    if review:
        findings = store.list_contract_findings(settings.db_path, review["id"])
    reviews = store.list_contract_reviews(settings.db_path, contract["id"], limit=20)
    playbook_info = None
    try:
        playbook = load_playbook(contract["contract_type"])
        playbook_info = {
            "version": playbook.get("version"),
            "title": playbook.get("title"),
            "jurisdiction": playbook.get("jurisdiction"),
            "rule_count": len(playbook.get("rules") or []),
            "disclaimer": playbook.get("disclaimer"),
        }
    except ValueError:
        playbook_info = None
    summary = contract_summary(contract)
    summary["status"] = "reviewed" if review else "pending_review"
    return {
        "contract": summary,
        "clauses": clauses,
        "review": review,
        "findings": findings,
        "risk_counts": _risk_counts(findings),
        "decision_counts": _decision_counts(findings),
        "reviews_count": len(reviews),
        "playbook": playbook_info,
        "stance_label": STANCES.get(contract.get("stance") or "party_a", contract.get("stance")),
    }


def list_contracts_with_status(settings: Settings, contracts: list[dict]) -> list[dict]:
    items: list[dict] = []
    for contract in contracts:
        review = store.get_latest_contract_review(settings.db_path, contract["id"])
        findings = store.list_contract_findings(settings.db_path, review["id"]) if review else []
        item = dict(contract)
        item["status"] = "reviewed" if review else "pending_review"
        item["risk_counts"] = _risk_counts(findings)
        item["findings_count"] = len(findings)
        item["latest_review"] = (
            {
                "id": review["id"],
                "mode": review["mode"],
                "status": review["status"],
                "created_at": review["created_at"],
            }
            if review
            else None
        )
        items.append(item)
    return items


def decide_finding(
    settings: Settings,
    contract: dict,
    finding_id: int,
    *,
    decision: str,
    note: str | None,
    actor: str,
) -> dict | None:
    finding = store.get_contract_finding(settings.db_path, contract["id"], finding_id)
    if not finding:
        return None
    store.set_finding_decision(
        settings.db_path,
        contract["id"],
        finding_id,
        decision=decision,
        note=note,
        actor=actor,
    )
    store.audit(
        settings.db_path,
        actor,
        "contract_finding_decision",
        {
            "contract_id": contract["id"],
            "finding_id": int(finding_id),
            "rule_id": finding["rule_id"],
            "decision": decision,
            "note": (note or "")[:200],
        },
        decision,
    )
    return store.get_contract_finding(settings.db_path, contract["id"], finding_id)


def build_report_markdown(
    settings: Settings,
    contract: dict,
    *,
    generated_by: str = "system",
) -> str:
    detail = contract_detail(settings, contract)
    review = detail["review"]
    findings = detail["findings"]
    playbook = detail.get("playbook") or {}
    lines: list[str] = []
    lines.append(f"# 合同审查报告：{contract['filename']}")
    lines.append("")
    lines.append(f"> {playbook.get('disclaimer') or DISCLAIMER}")
    lines.append("")
    lines.append("## 一、基本信息")
    lines.append("")
    lines.append(f"- 合同编号：`{contract['id']}`")
    lines.append(f"- 文件名：{contract['filename']}")
    lines.append(f"- 合同类型：{playbook.get('title') or contract['contract_type']}")
    lines.append(f"- 审核立场：{detail.get('stance_label')}")
    lines.append(f"- 部门 / 密级：{contract.get('department')} / {contract.get('classification')}")
    lines.append(f"- 上传人：{contract.get('uploaded_by')}")
    lines.append(f"- 条款数：{contract.get('clause_count')}（解析方式：{contract.get('parse_mode')}）")
    lines.append(f"- 报告生成人：{generated_by} · 生成时间（UTC）：{_now_iso()}")
    if review:
        lines.append(f"- 审查批次：`{review['id']}` · 规则库 {review['playbook_version']} · 模式 {review['mode']} · 状态 {review['status']}")
        lines.append(f"- 模型：{review.get('model') or '未调用 LLM'} · 输入/输出 tokens：{review.get('input_tokens', 0)}/{review.get('output_tokens', 0)}")
    lines.append("")
    if not review:
        lines.append("> 该合同尚未执行审查，请先在系统中发起审查。")
        return "\n".join(lines) + "\n"
    risk = detail["risk_counts"]
    decisions = detail["decision_counts"]
    lines.append("## 二、总体结论")
    lines.append("")
    lines.append(review.get("summary") or "")
    lines.append("")
    lines.append(
        f"- 风险数量：高风险 {risk['high']} / 中风险 {risk['medium']} / 低风险 {risk['low']}"
    )
    lines.append(
        f"- 人工复核：已接受 {decisions['accepted']} / 已驳回 {decisions['rejected']} / 待复核 {decisions['pending']}"
    )
    if review.get("warning"):
        lines.append(f"- 运行提示：{review['warning']}")
    lines.append("")
    lines.append("## 三、审查发现")
    lines.append("")
    if not findings:
        lines.append("未发现规则库范围内的问题（不代表合同无风险，仍需人工复核）。")
    else:
        for index, finding in enumerate(findings, start=1):
            severity_label = SEVERITY_LABELS.get(finding["severity"], finding["severity"])
            lines.append(f"### {index}. [{severity_label}] {finding['rule_title']}（{finding['rule_id']}）")
            lines.append("")
            if finding.get("clause_id"):
                lines.append(f"- 位置：{finding['clause_id']} · {finding.get('heading') or ''}")
            else:
                lines.append("- 位置：合同全文（未找到对应条款）")
            if finding.get("quote"):
                lines.append("- 原文引用：")
                lines.append("")
                lines.append(f"> {finding['quote']}")
                lines.append("")
            lines.append(f"- 问题说明：{finding.get('issue') or ''}")
            lines.append(f"- 修改建议：{finding.get('suggestion') or ''}")
            lines.append(
                f"- 来源：{finding.get('source')} · 置信度：{finding.get('confidence')} · 复核状态：{finding.get('decision') or 'pending'}"
            )
            if finding.get("decision_note"):
                lines.append(f"- 复核备注：{finding['decision_note']}")
            lines.append("")
    lines.append("## 四、免责声明")
    lines.append("")
    lines.append(DISCLAIMER)
    lines.append("")
    lines.append("本报告不构成对合同效力、可执行性或商业决策的保证；缺失条款由关键词/条款清单结构化检查产生，语义风险由 LLM 结合规则库给出，均可能漏报或误报，需法务复核。")
    return "\n".join(lines) + "\n"
