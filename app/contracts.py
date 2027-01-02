"""Contract review module (v1.0).

Capabilities:
- clause-level parsing with offsets; deterministic missing-clause checks, regex heuristics
  and cross-clause consistency checks (amount casing, dispute forum conflict, annex
  references, blank fields);
- entity extraction (parties, amounts, percentages, dates, periods, forum/law keywords);
- grounded LLM review with rule pre-filtering, reversible PII redaction, JSON repair/retry,
  mandatory verbatim quotes snapped to the contract, executable revisions
  (action / replacement_text / negotiation_tier), independent validator pass;
- review cache (contract sha + playbook + prompt + model key), async jobs with progress,
  clause-level version diff, DOCX tracked-changes redline export, reviewer decisions and
  rule-level analytics.

This is drafting assistance, not legal advice.
"""
from __future__ import annotations

import difflib
import hashlib
import io
import json
import re
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from . import observability, redaction, redline_docx, store
from .config import Settings
from .parsers import SUPPORTED_EXTENSIONS, parse_document
from .prompts import (
    CONTRACT_REVIEW_PROMPT,
    CONTRACT_REVIEW_PROMPT_VERSION,
    CONTRACT_VALIDATOR_PROMPT,
    CONTRACT_VALIDATOR_PROMPT_VERSION,
)

PLAYBOOKS_DIR = Path(__file__).resolve().parent.parent / "playbooks"
STANCES = {"party_a": "甲方视角", "party_b": "乙方视角"}
DEFAULT_CONTRACT_TYPE = "purchase_service"
SEVERITIES = ("high", "medium", "low")
SEVERITY_LABELS = {"high": "高风险", "medium": "中风险", "low": "低风险/提示"}
ACTIONS = ("replace", "insert", "delete", "comment")
ACTION_LABELS = {"replace": "替换", "insert": "新增", "delete": "删除", "comment": "仅提示"}
TIERS = ("must", "tradeable", "optional")
TIER_LABELS = {"must": "必须修改", "tradeable": "可谈判", "optional": "可选完善"}
DEFAULT_TIER_BY_SEVERITY = {"high": "must", "medium": "tradeable", "low": "optional"}
DECISIONS = ("pending", "accepted", "rejected")
DISCLAIMER = "本报告由 AI 辅助初审生成，仅用于内部初审与谈判准备，不构成法律意见；签署前必须由法务/执业律师复核。"

_WS_RE = re.compile(r"\s+")
_CLAUSE_HEADING_RE = re.compile(r"^(第[一二三四五六七八九十百千零〇两\d]+条)(?:\s|[:：、.．]|$)")
_ATTACHMENT_HEADING_RE = re.compile(r"^(附件[一二三四五六七八九十\d]+)(?:\s|[:：、.．]|$)")
_NUMBERED_HEADING_RE = re.compile(r"^(\d{1,2})[.、．]\s+\S")

_CN_DIGITS = {
    "零": 0, "〇": 0, "壹": 1, "贰": 2, "叁": 3, "肆": 4,
    "伍": 5, "陆": 6, "柒": 7, "捌": 8, "玖": 9,
}
_CN_UNITS = {"拾": 10, "佰": 100, "仟": 1000}
_CN_BIG = {"万": 10_000, "亿": 100_000_000}
_NUM_AMOUNT_RE = re.compile(
    r"(?:合同总价|合同金额|总价款|价款总额|总金额)[^。；;\n]{0,16}?"
    r"(?:人民币|RMB|[¥￥])?\s*([0-9][0-9,，]*(?:\.[0-9]+)?)\s*(万)?元"
)
_UPPER_AMOUNT_RE = re.compile(
    r"(?:大写|大写金额)\s*(?:为|[:：])?\s*[（(]?\s*(?:人民币)?\s*"
    r"([零〇壹贰叁肆伍陆柒捌玖拾佰仟万亿]+元(?:[零〇壹贰叁肆伍陆柒捌玖]角)?"
    r"(?:[零〇壹贰叁肆伍陆柒捌玖]分)?(?:整|正)?)"
)
_BLANK_RE = re.compile(r"_{3,}|＿{2,}")
_ANNEX_REF_RE = re.compile(r"附件[一二三四五六七八九十\d]+")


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
    items.sort(key=lambda item: (0 if item["contract_type"] == DEFAULT_CONTRACT_TYPE else 1, item["contract_type"]))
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
    """Return the verbatim slice of ``text`` matching ``quote`` (whitespace-insensitive)."""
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
    """Build full text + clause list from parsed pages (第X条 / 附件X / 1. / whole text)."""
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
        clauses.append(
            {
                "clause_id": heading["clause_id"],
                "idx": len(clauses),
                "heading": heading["heading"],
                "content": content,
                "page": page_for(start + lead),
                "char_start": start + lead,
                "char_end": start + lead + len(content),
            }
        )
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


def _tier_for(severity: str | None, explicit: str | None = None) -> str:
    if explicit in TIERS:
        return explicit
    return DEFAULT_TIER_BY_SEVERITY.get(severity or "medium", "tradeable")


def deterministic_missing_findings(clauses: list[dict], playbook: dict) -> list[dict]:
    full_lower = "".join(_normalize(clause["content"]) for clause in clauses).lower()
    findings: list[dict] = []
    for rule in playbook.get("rules") or []:
        missing = _rule_presence_missing(rule, full_lower)
        if not missing:
            continue
        tokens = " / ".join(missing[:4])
        severity = rule.get("missing_severity") or rule.get("severity") or "medium"
        replacement = rule.get("model_clause") or rule.get("suggested_fix") or ""
        findings.append(
            {
                "rule_id": rule["id"],
                "rule_title": rule.get("title") or rule["id"],
                "severity": severity,
                "category": "missing",
                "clause_id": None,
                "heading": None,
                "quote": "",
                "issue": f"合同全文未发现「{rule.get('title') or rule['id']}」相关条款（缺少关键词：{tokens}）。",
                "suggestion": rule.get("suggested_fix") or rule.get("guidance") or "补充相应条款。",
                "action": "insert",
                "replacement_text": replacement,
                "negotiation_tier": _tier_for(severity, rule.get("negotiation_tier")),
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
                severity = heuristic.get("severity") or rule.get("severity") or "medium"
                replacement = str(heuristic.get("replacement_text") or "")
                findings.append(
                    {
                        "rule_id": rule["id"],
                        "rule_title": rule.get("title") or rule["id"],
                        "severity": severity,
                        "category": rule.get("category") or "heuristic",
                        "clause_id": clause["clause_id"],
                        "heading": clause.get("heading"),
                        "quote": quote,
                        "issue": str(heuristic.get("issue") or "命中风险模式：{match}").format(match=rendered),
                        "suggestion": heuristic.get("suggestion") or rule.get("suggested_fix") or "",
                        "action": "replace" if replacement else "comment",
                        "replacement_text": replacement,
                        "negotiation_tier": _tier_for(severity, heuristic.get("negotiation_tier")),
                        "confidence": float(heuristic.get("confidence") or 0.8),
                        "source": "heuristic",
                        "meta": {"heuristic_id": heuristic.get("id"), "basis": rule.get("guidance")},
                    }
                )
    return findings


# ------------------------------------------------------- consistency checks (v1.0)
def parse_chinese_amount(raw: str) -> float | None:
    """Parse Chinese uppercase money like 伍拾万元整 / 贰拾肆万元整 into yuan."""
    s = (raw or "").strip().replace("人民币", "").replace(" ", "")
    if not s:
        return None
    s = s.replace("整", "").replace("正", "")
    if "元" in s:
        int_part, frac_part = s.split("元", 1)
    else:
        int_part, frac_part = s, ""
    total_int = 0
    section = 0
    number = 0
    seen = False
    for ch in int_part:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
            seen = True
        elif ch in _CN_UNITS:
            if number == 0:
                number = 1
            section += number * _CN_UNITS[ch]
            number = 0
            seen = True
        elif ch in _CN_BIG:
            section += number
            number = 0
            if ch == "万":
                total_int += section * 10_000
            else:
                total_int = (total_int + section) * 100_000_000
            section = 0
            seen = True
        else:
            return None
    value = total_int + section + number
    frac = 0.0
    num = 0
    for ch in frac_part:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
            seen = True
        elif ch == "角":
            frac += num * 0.1
            num = 0
        elif ch == "分":
            frac += num * 0.01
            num = 0
        else:
            return None
    if not seen:
        return None
    return round(value + frac, 2)


def _check_amount_case(clauses: list[dict]) -> list[dict]:
    numeric = None
    upper = None
    for clause in clauses:
        content = clause.get("content") or ""
        if numeric is None:
            match = _NUM_AMOUNT_RE.search(content)
            if match:
                try:
                    value = float(match.group(1).replace(",", "").replace("，", ""))
                    if match.group(2):
                        value *= 10_000
                    quote = locate_quote(content, match.group(0)) or match.group(0).strip()
                    numeric = {"value": round(value, 2), "clause": clause, "quote": quote}
                except ValueError:
                    pass
        if upper is None:
            match = _UPPER_AMOUNT_RE.search(content)
            if match:
                parsed = parse_chinese_amount(match.group(1))
                if parsed is not None:
                    quote = locate_quote(content, match.group(0)) or match.group(0).strip()
                    upper = {"value": parsed, "raw": match.group(1), "clause": clause, "quote": quote}
        if numeric and upper:
            break
    if not numeric or not upper:
        return []
    if abs(numeric["value"] - upper["value"]) <= 0.01:
        return []
    clause = upper["clause"] or numeric["clause"]
    return [
        {
            "clause_id": upper["clause"]["clause_id"],
            "heading": upper["clause"].get("heading"),
            "quote": upper["quote"],
            "issue": (
                f"合同总价小写金额折算为 ¥{numeric['value']:,.2f}，大写金额「{upper['raw']}」折算为 "
                f"¥{upper['value']:,.2f}，两者不一致。"
            ),
            "suggestion": "核对并统一合同总价的大小写金额；金额不一致时通常以大写为准，但会引发争议，签署前必须更正一致。",
            "meta": {"numeric_amount": numeric["value"], "upper_amount": upper["value"], "upper_raw": upper["raw"]},
        }
    ]


def _sentence_for(content: str, predicate: Callable[[str], bool]) -> str | None:
    for raw in re.split(r"(?<=[。；;])|\n", content or ""):
        sentence = raw.strip()
        if sentence and predicate(sentence):
            return sentence
    return None


def _check_dispute_conflict(clauses: list[dict]) -> list[dict]:
    arbit_clause = None
    arbit_sentence = None
    court_clause = None
    court_sentence = None

    def _arbit(s: str) -> bool:
        return "仲裁" in s

    def _court(s: str) -> bool:
        if not re.search(r"人民法院|法院管辖|提起诉讼|向.{0,10}法院起诉", s):
            return False
        return not re.search(r"(?:申请|强制)执行|执行阶段", s)

    for clause in clauses:
        content = clause.get("content") or ""
        if arbit_sentence is None:
            found = _sentence_for(content, _arbit)
            if found:
                arbit_clause, arbit_sentence = clause, found
        if court_sentence is None:
            found = _sentence_for(content, _court)
            if found:
                court_clause, court_sentence = clause, found
        if arbit_sentence and court_sentence:
            break
    if not arbit_sentence or not court_sentence:
        return []
    clause = arbit_clause
    quote = locate_quote(clause["content"], arbit_sentence) or arbit_sentence.strip()
    return [
        {
            "clause_id": clause["clause_id"],
            "heading": clause.get("heading"),
            "quote": quote,
            "issue": "争议解决条款同时约定了仲裁与诉讼（或先仲裁后诉讼），两种管辖约定并存可能导致条款冲突或无效。",
            "suggestion": "二者择一并保持唯一、明确：删除其中一种，只保留明确的仲裁委员会名称，或只保留有管辖权的人民法院。",
            "meta": {
                "arbitration_clause": arbit_clause["clause_id"],
                "litigation_clause": court_clause["clause_id"],
                "arbitration_text": arbit_sentence[:120],
                "litigation_text": court_sentence[:120],
            },
        }
    ]


def _check_annex_refs(clauses: list[dict]) -> list[dict]:
    attached = {
        clause["clause_id"]
        for clause in clauses
        if _ATTACHMENT_HEADING_RE.match((clause.get("clause_id") or "") + " ")
    }
    results: list[dict] = []
    seen: set[str] = set()
    for clause in clauses:
        content = clause.get("content") or ""
        for match in _ANNEX_REF_RE.finditer(content):
            name = match.group(0)
            if name in seen or name in attached:
                continue
            seen.add(name)
            quote = locate_quote(content, name) or name
            results.append(
                {
                    "clause_id": clause["clause_id"],
                    "heading": clause.get("heading"),
                    "quote": quote,
                    "issue": f"合同正文引用了「{name}」，但未发现对应的附件标题或正文（附件可能缺失）。",
                    "suggestion": f"补充{name}的完整正文并与正文引用保持一致；如无需附件，请删除或修改该引用。",
                    "meta": {"annex": name},
                }
            )
    return results


def _check_blank_fields(clauses: list[dict]) -> list[dict]:
    results: list[dict] = []
    for clause in clauses:
        content = clause.get("content") or ""
        for match in _BLANK_RE.finditer(content):
            start = max(0, match.start() - 12)
            end = min(len(content), match.end() + 12)
            quote = content[start:end]
            results.append(
                {
                    "clause_id": clause["clause_id"],
                    "heading": clause.get("heading"),
                    "quote": quote,
                    "issue": f"条款中存在未填写的空白字段（{match.group(0)}）。",
                    "suggestion": "签署前填写完整或删除空白项；无法确定的字段应明确标注处理方式，避免留空引发争议。",
                    "meta": {"blank": match.group(0)},
                }
            )
            if len(results) >= 5:
                return results
    return results


def consistency_findings(clauses: list[dict], playbook: dict) -> list[dict]:
    rules = {rule["id"]: rule for rule in playbook.get("rules") or []}
    findings: list[dict] = []
    for check in playbook.get("consistency_checks") or []:
        kind = check.get("kind")
        rule_id = check.get("rule_id") or "R10"
        rule = rules.get(rule_id) or {}
        if kind == "amount_case_match":
            raw_items = _check_amount_case(clauses)
        elif kind == "dispute_forum_conflict":
            raw_items = _check_dispute_conflict(clauses)
        elif kind == "annex_reference_exists":
            raw_items = _check_annex_refs(clauses)
        elif kind == "blank_fields":
            raw_items = _check_blank_fields(clauses)
        else:
            raw_items = []
        for raw in raw_items:
            severity = raw.get("severity") or check.get("severity") or rule.get("severity") or "medium"
            if severity not in SEVERITIES:
                severity = "medium"
            action = raw.get("action") or check.get("action") or "comment"
            if action not in ACTIONS:
                action = "comment"
            replacement = str(raw.get("replacement_text") or check.get("replacement_text") or "")
            findings.append(
                {
                    "rule_id": rule_id,
                    "rule_title": rule.get("title") or rule_id,
                    "severity": severity,
                    "category": "consistency",
                    "clause_id": raw.get("clause_id"),
                    "heading": raw.get("heading"),
                    "quote": raw.get("quote") or "",
                    "issue": raw.get("issue") or "",
                    "suggestion": raw.get("suggestion") or check.get("suggestion") or rule.get("suggested_fix") or "",
                    "action": action,
                    "replacement_text": replacement,
                    "negotiation_tier": _tier_for(severity, raw.get("negotiation_tier") or check.get("negotiation_tier")),
                    "confidence": float(check.get("confidence") or 0.95),
                    "source": "consistency",
                    "meta": {"check_id": check.get("id"), "check_kind": kind, **(raw.get("meta") or {})},
                }
            )
    return findings


# ------------------------------------------------------------- entity extraction
def extract_entities(clauses: list[dict]) -> dict:
    full = "\n".join(clause.get("content") or "" for clause in clauses)
    parties: dict[str, str] = {}
    for label, key in (("甲方", "party_a"), ("乙方", "party_b")):
        match = re.search(rf"^\s*{label}\s*[:：]\s*([^\n（(]{{1,40}})", full, re.M)
        if match:
            parties[key] = match.group(1).strip()

    amounts: list[dict] = []
    percentages: list[dict] = []
    dates: list[str] = []
    periods: list[str] = []
    for clause in clauses:
        content = clause.get("content") or ""
        cid = clause["clause_id"]
        for match in re.finditer(r"(?<![0-9])([0-9][0-9,，]*(?:\.[0-9]+)?)\s*(万)?\s*元", content):
            try:
                value = float(match.group(1).replace(",", "").replace("，", ""))
            except ValueError:
                continue
            if match.group(2):
                value *= 10_000
            if len(amounts) < 20:
                amounts.append({"raw": match.group(0).strip(), "value": round(value, 2), "clause_id": cid})
        for match in re.finditer(r"(\d{1,3}(?:\.\d+)?)\s*%", content):
            if len(percentages) < 20:
                percentages.append(
                    {"value": float(match.group(1)), "raw": match.group(0).strip(), "clause_id": cid}
                )
    for match in re.finditer(r"20\d{2}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日", full):
        token = re.sub(r"\s+", " ", match.group(0)).strip()
        if token not in dates and len(dates) < 15:
            dates.append(token)
    for match in re.finditer(r"(?<![0-9])\d{1,3}\s*个?(?:工作日|自然日|日|天|个月|月|年)", full):
        token = match.group(0).strip()
        if token not in periods and len(periods) < 20:
            periods.append(token)
    uppercase_amounts: list[dict] = []
    for match in _UPPER_AMOUNT_RE.finditer(full):
        parsed = parse_chinese_amount(match.group(1))
        if len(uppercase_amounts) < 10:
            uppercase_amounts.append(
                {"raw": match.group(0).strip(), "text": match.group(1), "value": parsed}
            )
    governing_law = []
    for match in re.finditer(r"适用[^。；;\n]{0,24}?(?:法律|法)", full):
        token = re.sub(r"\s+", " ", match.group(0)).strip()
        if token not in governing_law and len(governing_law) < 3:
            governing_law.append(token)
    forums = []
    for match in re.finditer(r"[^。；;\n]{0,14}(?:仲裁委员会|仲裁中心|人民法院)[^。；;\n]{0,8}", full):
        token = re.sub(r"\s+", " ", match.group(0)).strip()
        if token not in forums and len(forums) < 3:
            forums.append(token)
    return {
        "parties": parties,
        "amounts": amounts,
        "uppercase_amounts": uppercase_amounts,
        "percentages": percentages,
        "dates": dates,
        "periods": periods,
        "governing_law": governing_law,
        "dispute_forums": forums,
    }


# ------------------------------------------------------------ rule pre-selection
def select_rules(playbook: dict, clauses: list[dict]) -> list[dict]:
    """Keep rules whose trigger keywords appear in the contract (or that have no triggers)."""
    full_norm = "".join(_normalize(clause.get("content") or "") for clause in clauses).lower()
    rules = list(playbook.get("rules") or [])
    selected = []
    for rule in rules:
        triggers = rule.get("triggers") or []
        if not triggers or any(str(token).lower() in full_norm for token in triggers):
            selected.append(rule)
    return selected or rules


# ------------------------------------------------------------------- LLM calls
def _compact_rules(rules: list[dict]) -> list[dict]:
    return [
        {
            "id": rule["id"],
            "title": rule.get("title"),
            "required": bool(rule.get("required")),
            "severity": rule.get("severity"),
            "check_points": rule.get("check_points") or [],
            "guidance": rule.get("guidance") or "",
            "suggested_fix": rule.get("suggested_fix") or "",
        }
        for rule in rules
    ]


def _build_user_content(
    playbook: dict,
    contract: dict,
    clauses: list[dict],
    stance: str,
    max_chars: int,
    rules: list[dict] | None = None,
) -> tuple[str, int, int, bool]:
    rules = rules if rules is not None else list(playbook.get("rules") or [])
    compact_rules = _compact_rules(rules)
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
        f"【审查规则库（{playbook.get('version')}，本次相关规则 {len(compact_rules)} 条）】\n"
        f"{json.dumps(compact_rules, ensure_ascii=False)}\n\n"
        f"【合同条款清单（共 {len(clauses)} 条，本次提供 {len(selected)} 条）】\n{clause_text}"
    )
    return content, len(selected), len(clauses), truncated


def _post_chat(settings: Settings, system_prompt: str, user_content: str) -> tuple[str, dict]:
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


def call_review_llm(settings: Settings, system_prompt: str, user_content: str) -> tuple[str, dict]:
    return _post_chat(settings, system_prompt, user_content)


def call_validator_llm(settings: Settings, system_prompt: str, user_content: str) -> tuple[str, dict]:
    return _post_chat(settings, system_prompt, user_content)


def parse_review_json(text: str) -> dict:
    cleaned = (text or "").strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("LLM 输出不是 JSON 对象")
    chunk = cleaned[start : end + 1]
    try:
        data = json.loads(chunk, strict=False)
    except ValueError:
        # tolerate trailing commas before } / ] and raw newlines inside strings
        repaired = re.sub(r",\s*([}\]])", r"\1", chunk)
        try:
            data = json.loads(repaired, strict=False)
        except ValueError as exc:
            raise ValueError(f"LLM 输出 JSON 解析失败：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("LLM 输出不是 JSON 对象")
    return data


def _validate_llm_findings(
    payload: dict,
    clauses: list[dict],
    playbook: dict,
    *,
    mapping: dict[str, str] | None = None,
    allowed_rule_ids: set[str] | None = None,
) -> tuple[list[dict], str, int, int]:
    mapping = mapping or {}

    def restore(value: Any) -> str:
        return redaction.restore(str(value or ""), mapping).strip()

    rules = {rule["id"]: rule for rule in playbook.get("rules") or []}
    if allowed_rule_ids is not None:
        rules = {rule_id: rule for rule_id, rule in rules.items() if rule_id in allowed_rule_ids}
    raw_findings = payload.get("findings")
    if raw_findings is None:
        raw_findings = []
    if not isinstance(raw_findings, list):
        raise ValueError("findings 必须是数组")
    summary = restore(payload.get("summary"))[:1000]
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
        quote_raw = restore(item.get("quote"))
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
        issue = restore(item.get("issue"))[:1000]
        suggestion = restore(item.get("suggestion"))[:1500]
        if not issue:
            dropped_invalid += 1
            continue
        replacement = restore(item.get("replacement_text"))[:2000]
        action = str(item.get("action") or "").strip().lower()
        if action not in ACTIONS:
            action = "replace" if replacement else "comment"
        if action == "replace" and not replacement:
            action = "comment"
        if action in {"delete", "comment"}:
            replacement = ""
        tier = str(item.get("negotiation_tier") or "").strip().lower()
        if tier not in TIERS:
            tier = _tier_for(severity)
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
                "issue": issue,
                "suggestion": (suggestion or rule.get("suggested_fix") or "")[:1500],
                "action": action,
                "replacement_text": replacement,
                "negotiation_tier": tier,
                "confidence": round(confidence, 3),
                "source": "llm",
                "meta": {
                    "basis": rule.get("guidance"),
                    "llm_clause_id": str(item.get("clause_id") or ""),
                },
            }
        )
    return accepted, summary, dropped_unverified, dropped_invalid


def _verify_findings(
    settings: Settings,
    validator_fn: Callable[[Settings, str, str], tuple[str, dict]],
    findings: list[dict],
    playbook: dict,
) -> tuple[list[dict], int, dict, dict]:
    """Independent second-pass filter. Returns (kept_findings, dropped_count, usage, info)."""
    if not findings:
        return findings, 0, {"input_tokens": 0, "output_tokens": 0}, {"verdicts": {}}
    rules = {rule["id"]: rule for rule in playbook.get("rules") or []}
    used_rule_ids: list[str] = []
    payload = []
    for index, finding in enumerate(findings):
        rule_id = finding.get("rule_id")
        if rule_id not in used_rule_ids:
            used_rule_ids.append(rule_id)
        quote_masked, _, _ = redaction.redact(finding.get("quote") or "")
        issue_masked, _, _ = redaction.redact(finding.get("issue") or "")
        payload.append(
            {
                "ref": index,
                "rule_id": rule_id,
                "rule_title": finding.get("rule_title"),
                "quote": quote_masked[:400],
                "issue": issue_masked[:400],
                "severity": finding.get("severity"),
            }
        )
    rule_defs = _compact_rules([rules[rid] for rid in used_rule_ids if rid in rules])
    user_content = json.dumps({"rules": rule_defs, "findings": payload}, ensure_ascii=False)
    raw, usage = validator_fn(settings, CONTRACT_VALIDATOR_PROMPT, user_content)
    data = parse_review_json(raw)
    verdicts_raw = data.get("verdicts")
    if not isinstance(verdicts_raw, list):
        raise ValueError("校验输出缺少 verdicts 数组")
    verdicts: dict[int, dict] = {}
    for item in verdicts_raw:
        if not isinstance(item, dict):
            continue
        try:
            ref = int(item.get("ref"))
        except (TypeError, ValueError):
            continue
        verdict = str(item.get("verdict") or "").strip().lower()
        if verdict in {"valid", "invalid", "uncertain"}:
            verdicts[ref] = {"verdict": verdict, "reason": str(item.get("reason") or "")[:160]}
    kept: list[dict] = []
    dropped = 0
    stats = {"valid": 0, "invalid": 0, "uncertain": 0, "unreviewed": 0}
    for index, finding in enumerate(findings):
        verdict_info = verdicts.get(index)
        meta = dict(finding.get("meta") or {})
        if verdict_info is None:
            stats["unreviewed"] += 1
            meta["validator"] = "unreviewed"
            kept.append({**finding, "meta": meta})
            continue
        verdict = verdict_info["verdict"]
        stats[verdict] += 1
        meta["validator"] = verdict
        meta["validator_reason"] = verdict_info["reason"]
        if verdict == "invalid":
            dropped += 1
            continue
        updated = {**finding, "meta": meta}
        if verdict == "uncertain":
            updated["confidence"] = round(min(1.0, float(finding.get("confidence") or 0.5) * 0.7), 3)
        kept.append(updated)
    return kept, dropped, usage, {"verdicts": stats}


# ------------------------------------------------------------ resolve / dedupe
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


def hashlib_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def detect_tracked_changes(data: bytes) -> int:
    """Count Word tracked-change / comment markers in a DOCX (0 for other formats)."""
    if not zipfile.is_zipfile(io.BytesIO(data)):
        return 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if "word/document.xml" not in archive.namelist():
                return 0
            xml = archive.read("word/document.xml").decode("utf-8", "ignore")
    except (zipfile.BadZipFile, OSError, KeyError):
        return 0
    inserted = len(re.findall(r"<w:ins[ >]", xml))
    deleted = len(re.findall(r"<w:del[ >]", xml))
    comments = len(re.findall(r"<w:commentRangeStart[ >]", xml))
    return inserted + deleted + comments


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
        "previous_contract_id": contract.get("previous_contract_id"),
        "tracked_changes": int(contract.get("tracked_changes") or 0),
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
    previous_contract_id: str | None = None,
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
    previous_id = (previous_contract_id or "").strip() or None
    if previous_id and store.get_contract(settings.db_path, previous_id) is None:
        raise ValueError("上一版本合同不存在")
    pages = parse_document(filename, data)
    full_text, clauses, parse_mode = segment_clauses(pages)
    if not clauses:
        raise ValueError("未解析出合同条款")
    digest = hashlib_sha256(data)
    tracked_changes = detect_tracked_changes(data) if suffix == ".docx" else 0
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
        "previous_contract_id": previous_id,
        "tracked_changes": tracked_changes,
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
            "previous_contract_id": previous_id,
            "tracked_changes": tracked_changes,
        },
        "ok",
    )
    return {"contract": contract_summary(contract), "clauses": clauses}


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
        key = item.get("decision") or "pending"
        counts[key] = counts.get(key, 0) + 1
    return counts


def _emit(progress, stage: str, percent: int, message: str) -> None:
    if progress is None:
        return
    try:
        progress(stage, percent, message)
    except Exception:  # noqa: BLE001 - progress reporting must never break review
        pass


def build_cache_key(settings: Settings, contract: dict, playbook: dict, llm_available: bool) -> str:
    parts = [
        contract.get("sha256") or "",
        contract.get("contract_type") or "",
        contract.get("stance") or "",
        str(playbook.get("version") or ""),
        CONTRACT_REVIEW_PROMPT_VERSION,
        CONTRACT_VALIDATOR_PROMPT_VERSION,
        settings.llm_model if llm_available else "rules_only",
        "verify" if settings.contract_verify_llm else "noverify",
        "pii" if settings.contract_pii_redaction else "nopii",
        str(settings.contract_max_chars),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:24]


def _clone_cached_review(
    settings: Settings, contract: dict, cached: dict, actor: str, cache_key: str
) -> dict:
    new_id = "crv_" + uuid.uuid4().hex[:12]
    meta = dict(cached.get("meta") or {})
    meta["cached"] = True
    meta["cached_from"] = cached["id"]
    review = dict(cached)
    review.update(
        {
            "id": new_id,
            "contract_id": contract["id"],
            "created_by": actor,
            "created_at": _now_iso(),
            "cache_key": cache_key,
            "meta": meta,
        }
    )
    store.insert_contract_review(settings.db_path, review)
    old_findings = store.list_contract_findings(settings.db_path, cached["id"])
    clones = []
    for finding in old_findings:
        clone = {
            key: finding.get(key)
            for key in (
                "rule_id", "rule_title", "severity", "category", "clause_id", "heading", "quote",
                "issue", "suggestion", "action", "replacement_text", "negotiation_tier",
                "confidence", "source",
            )
        }
        clone.update(
            {
                "review_id": new_id,
                "contract_id": contract["id"],
                "decision": "pending",
                "meta": dict(finding.get("meta") or {}),
            }
        )
        clones.append(clone)
    store.insert_contract_findings(settings.db_path, clones)
    detail = contract_detail(settings, contract)
    return {
        "review": detail["review"],
        "findings": detail["findings"],
        "contract": detail["contract"],
        "log_id": review.get("log_id"),
        "prompt_version": review.get("prompt_version"),
        "cost": review.get("cost", 0),
        "currency": review.get("currency", "CNY"),
        "input_tokens": review.get("input_tokens", 0),
        "output_tokens": review.get("output_tokens", 0),
        "cached": True,
    }


def run_contract_review(
    settings: Settings,
    contract: dict,
    *,
    actor: str = "system",
    force: bool = False,
    llm_fn: Callable[[Settings, str, str], tuple[str, dict]] | None = None,
    validator_fn: Callable[[Settings, str, str], tuple[str, dict]] | None = None,
    progress: Callable[[str, int, str], None] | None = None,
) -> dict:
    started = time.perf_counter()
    _emit(progress, "loading", 5, "加载条款与规则库")
    clauses = store.get_contract_clauses(settings.db_path, contract["id"])
    playbook = load_playbook(contract["contract_type"])
    stance = contract.get("stance") or "party_a"
    llm_available = settings.llm_enabled or llm_fn is not None
    cache_key = build_cache_key(settings, contract, playbook, llm_available)

    if not force:
        cached = store.find_contract_review_by_cache_key(settings.db_path, cache_key)
        if cached:
            _emit(progress, "cache", 15, "命中缓存，复用已有审查结果")
            result = _clone_cached_review(settings, contract, cached, actor, cache_key)
            store.audit(
                settings.db_path,
                actor,
                "contract_review_cache_hit",
                {"contract_id": contract["id"], "review_id": result["review"]["id"], "cached_from": cached["id"],
                 "cache_key": cache_key},
                "cache_hit",
            )
            _emit(progress, "completed", 100, "已复用缓存审查结果")
            return result

    _emit(progress, "deterministic", 20, "规则缺失检查、启发式与一致性检查")
    entities = extract_entities(clauses)
    deterministic = deterministic_missing_findings(clauses, playbook)
    heuristic = heuristic_findings(clauses, playbook)
    consistency = consistency_findings(clauses, playbook)
    missing_ids = {item["rule_id"] for item in deterministic}

    warnings: list[str] = []
    if contract.get("tracked_changes"):
        warnings.append(
            f"上传文件含 {int(contract['tracked_changes'])} 处 Word 修订/批注标记，请确认是否存在未接受的隐藏修订。"
        )
    llm_findings: list[dict] = []
    summary = ""
    tokens = {"input_tokens": 0, "output_tokens": 0}
    model: str | None = None
    dropped_unverified = 0
    dropped_invalid = 0
    dropped_validator = 0
    pii_redacted = 0
    validator_applied = False
    validator_stats: dict = {}
    used_llm = False
    llm_started_at: float | None = None
    llm_ms: float | None = None
    reviewed_clauses = len(clauses)
    truncated = False
    selected_rules: list[dict] = []

    if llm_available:
        selected_rules = select_rules(playbook, clauses)
        if settings.contract_pii_redaction:
            prompt_clauses, pii_map, pii_redacted = redaction.redact_clauses(clauses)
        else:
            prompt_clauses, pii_map = clauses, {}
        user_content, reviewed_clauses, total_clauses, truncated = _build_user_content(
            playbook, contract, prompt_clauses, stance, settings.contract_max_chars, selected_rules
        )
        if truncated:
            warnings.append(f"合同较长，本次仅审查前 {reviewed_clauses}/{total_clauses} 条条款。")
        if pii_redacted:
            warnings.append(f"送审模型前已脱敏 {pii_redacted} 处敏感信息（引用与改写输出已还原）。")
        _emit(progress, "llm_review", 45, f"LLM 初审中（相关规则 {len(selected_rules)} 条）")
        llm_started_at = time.perf_counter()
        caller = llm_fn or call_review_llm
        try:
            payload: dict | None = None
            attempt_content = user_content
            for attempt in range(settings.contract_json_retries + 1):
                raw_text, usage = caller(settings, CONTRACT_REVIEW_PROMPT, attempt_content)
                tokens["input_tokens"] += int(usage.get("input_tokens") or 0)
                tokens["output_tokens"] += int(usage.get("output_tokens") or 0)
                if tokens["input_tokens"] or tokens["output_tokens"]:
                    model = settings.llm_model
                try:
                    payload = parse_review_json(raw_text)
                    break
                except ValueError as exc:
                    if attempt >= settings.contract_json_retries:
                        raise
                    warnings.append(f"LLM 输出不是合法 JSON，已自动重试（{str(exc)[:60]}）")
                    attempt_content = (
                        user_content
                        + "\n\n上次输出无法解析为合法 JSON：请仅输出一个合法 JSON 对象，不要 Markdown 代码块或解释文字。"
                    )
            if payload is None:
                raise ValueError("LLM 未返回可解析 JSON")
            llm_findings, summary, dropped_unverified, dropped_invalid = _validate_llm_findings(
                payload,
                clauses,
                playbook,
                mapping=pii_map,
                allowed_rule_ids={rule["id"] for rule in selected_rules},
            )
            used_llm = True
            model = model or settings.llm_model
            if llm_findings and (settings.contract_verify_llm or validator_fn is not None):
                _emit(progress, "validating", 78, "独立校验过滤过度报告")
                try:
                    vfn = validator_fn or call_validator_llm
                    llm_findings, dropped_validator, v_usage, v_info = _verify_findings(
                        settings, vfn, llm_findings, playbook
                    )
                    tokens["input_tokens"] += int(v_usage.get("input_tokens") or 0)
                    tokens["output_tokens"] += int(v_usage.get("output_tokens") or 0)
                    validator_applied = True
                    validator_stats = v_info.get("verdicts") or {}
                    if dropped_validator:
                        warnings.append(f"独立校验判定 {dropped_validator} 条初审发现证据不足，已自动丢弃。")
                except Exception as exc:  # noqa: BLE001 - validator failure keeps review findings
                    warnings.append(f"独立校验失败，保留初审发现：{type(exc).__name__}: {str(exc)[:120]}")
        except Exception as exc:  # noqa: BLE001 - keep deterministic findings
            warnings.append(
                f"LLM 审查失败，本次仅输出结构化检查结果：{type(exc).__name__}: {str(exc)[:160]}"
            )
        llm_ms = round((time.perf_counter() - llm_started_at) * 1000, 1)
    else:
        warnings.append("未配置 LLM：本次仅执行缺失条款检查、启发式规则与一致性检查，未做语义级审查。")

    findings = _dedupe_findings(deterministic + heuristic + consistency + llm_findings)
    if not summary:
        counts = _risk_counts(findings)
        summary = (
            f"结构化检查发现 {len(deterministic)} 项缺失条款、{len(heuristic)} 项启发式风险、"
            f"{len(consistency)} 项交叉一致性提示"
            + (f"；LLM 审查补充 {len(llm_findings)} 项" if used_llm else "；未执行 LLM 语义审查")
            + f"。风险分布：高 {counts['high']} / 中 {counts['medium']} / 低 {counts['low']}。"
        )
    risk_counts = _risk_counts(findings)
    status = "completed" if (used_llm or not llm_available) else "partial"
    if llm_fn is not None and not used_llm:
        status = "partial"
    mode = "llm_plus_rules" if used_llm else "rules_only"
    warning = "；".join(warnings) if warnings else None
    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    review_id = "crv_" + uuid.uuid4().hex[:12]

    review_meta = {
        "playbook_version": playbook.get("version"),
        "prompt_version": CONTRACT_REVIEW_PROMPT_VERSION,
        "validator_prompt_version": CONTRACT_VALIDATOR_PROMPT_VERSION,
        "rules_total": len(playbook.get("rules") or []),
        "rules_considered": len(selected_rules) if llm_available else 0,
        "findings_count": len(findings),
        "risk_counts": risk_counts,
        "missing_rules": sorted(missing_ids),
        "dropped_unverified": dropped_unverified,
        "dropped_invalid": dropped_invalid,
        "dropped_validator": dropped_validator,
        "pii_redacted": pii_redacted,
        "validator_applied": validator_applied,
        "validator_stats": validator_stats,
        "entities": entities,
        "cached": False,
        "reviewed_clauses": reviewed_clauses,
        "total_clauses": len(clauses),
        "truncated": truncated,
        "sources": {
            "deterministic": len(deterministic),
            "heuristic": len(heuristic),
            "consistency": len(consistency),
            "llm": len(llm_findings),
        },
    }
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
            **{key: value for key, value in review_meta.items() if key not in {"entities"}},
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
        "dropped_invalid": dropped_invalid,
        "dropped_validator": dropped_validator,
        "pii_redacted": pii_redacted,
        "validator_applied": int(validator_applied),
        "cache_key": cache_key,
        "log_id": log_info["log_id"],
        "created_by": actor,
        "created_at": _now_iso(),
        "meta": review_meta,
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
        meta["dropped_validator"] = dropped_validator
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
            "dropped_validator": dropped_validator,
            "pii_redacted": pii_redacted,
            "validator_applied": validator_applied,
            "cache_key": cache_key,
        },
        status,
    )
    _emit(progress, "saving", 95, "保存审查结果")
    detail = contract_detail(settings, contract)
    _emit(progress, "completed", 100, "审查完成")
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
        "cached": False,
    }


# ----------------------------------------------------------------- async jobs
def start_contract_review_job(
    settings: Settings,
    contract: dict,
    *,
    actor: str = "system",
    force: bool = False,
) -> dict:
    """Queue an async contract review on the durable job queue (v1.3, P0-1).

    The job row is created in ``contract_review_jobs`` immediately so clients can
    poll progress; a durable ``jobs`` row of kind ``contract.review`` executes it
    on a worker (in-process thread or ``python -m app.jobs``). If the process
    dies mid-review the lease expires and another worker re-runs it.
    """
    the_job_id = "cjob_" + uuid.uuid4().hex[:12]
    store.create_contract_job(settings.db_path, the_job_id, contract["id"], actor=actor, force=force)
    from . import job_handlers

    job_handlers.submit(
        settings,
        job_handlers.KIND_CONTRACT_REVIEW,
        {
            "contract_job_id": the_job_id,
            "contract_id": contract["id"],
            "actor": actor,
            "force": bool(force),
        },
        idempotency_key=f"contract-job:{the_job_id}",
        max_attempts=max(2, settings.job_max_attempts),
    )
    return store.get_contract_job(settings.db_path, the_job_id) or {}


# ------------------------------------------------------------ detail / listing / diff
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
            "negotiation_tiers": TIER_LABELS,
            "actions": ACTION_LABELS,
        }
    except ValueError:
        playbook_info = None
    summary = contract_summary(contract)
    summary["status"] = "reviewed" if review else "pending_review"
    entities = (review or {}).get("meta", {}).get("entities") or {}
    return {
        "contract": summary,
        "clauses": clauses,
        "review": review,
        "findings": findings,
        "risk_counts": _risk_counts(findings),
        "decision_counts": _decision_counts(findings),
        "reviews_count": len(reviews),
        "playbook": playbook_info,
        "entities": entities,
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


def diff_contracts(settings: Settings, old_contract: dict, new_contract: dict) -> dict:
    def key_of(clause: dict, index: int) -> str:
        clause_id = clause.get("clause_id")
        if clause_id and clause_id not in {"全文"}:
            return str(clause_id)
        return f"#{index}"

    old_clauses = store.get_contract_clauses(settings.db_path, old_contract["id"])
    new_clauses = store.get_contract_clauses(settings.db_path, new_contract["id"])
    old_map = {key_of(clause, idx): clause for idx, clause in enumerate(old_clauses)}
    new_map = {key_of(clause, idx): clause for idx, clause in enumerate(new_clauses)}
    added, removed, changed = [], [], []
    for key, clause in new_map.items():
        if key not in old_map:
            added.append(
                {"clause_id": key, "heading": clause.get("heading"), "content": clause.get("content") or ""}
            )
        elif _normalize(old_map[key].get("content")) != _normalize(clause.get("content")):
            changed.append(
                {
                    "clause_id": key,
                    "heading": clause.get("heading"),
                    "old_content": old_map[key].get("content") or "",
                    "new_content": clause.get("content") or "",
                }
            )
    for key, clause in old_map.items():
        if key not in new_map:
            removed.append(
                {"clause_id": key, "heading": clause.get("heading"), "content": clause.get("content") or ""}
            )
    # whole-text fallback (#0) has no stable clause ids: treat as changed if texts differ
    counts = {
        "added": len(added),
        "removed": len(removed),
        "changed": len(changed),
        "unchanged": max(0, len(new_map) - len(added) - len(changed)),
    }
    return {
        "old_contract": {"id": old_contract["id"], "filename": old_contract["filename"],
                         "created_at": old_contract["created_at"]},
        "new_contract": {"id": new_contract["id"], "filename": new_contract["filename"],
                         "created_at": new_contract["created_at"]},
        "counts": counts,
        "added": added,
        "removed": removed,
        "changed": changed,
    }


# ------------------------------------------------------------------ redline / report
def build_redline(settings: Settings, contract: dict, *, include_pending: bool = True, only_accepted: bool = False) -> bytes:
    detail = contract_detail(settings, contract)
    if not detail.get("review"):
        raise ValueError("该合同尚未执行审查，无法生成修订稿")
    return redline_docx.build_redline_docx(
        contract,
        detail["clauses"],
        detail["findings"],
        include_pending=include_pending,
        only_accepted=only_accepted,
    )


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
    if contract.get("previous_contract_id"):
        lines.append(f"- 上一版本合同：`{contract['previous_contract_id']}`")
    if contract.get("tracked_changes"):
        lines.append(f"- 上传文件含 Word 修订/批注标记：{contract['tracked_changes']} 处（请核对隐藏修订）")
    lines.append(f"- 报告生成人：{generated_by} · 生成时间（UTC）：{_now_iso()}")
    if review:
        lines.append(f"- 审查批次：`{review['id']}` · 规则库 {review['playbook_version']} · 模式 {review['mode']} · 状态 {review['status']}")
        lines.append(f"- 模型：{review.get('model') or '未调用 LLM'} · 输入/输出 tokens：{review.get('input_tokens', 0)}/{review.get('output_tokens', 0)}")
        if review.get("pii_redacted"):
            lines.append(f"- 送审前脱敏：{review['pii_redacted']} 处敏感信息（输出已还原）")
        if review.get("validator_applied"):
            lines.append(f"- 独立校验：已执行，自动丢弃 {review.get('dropped_validator', 0)} 条低可信发现")
        if (review.get("meta") or {}).get("cached"):
            lines.append(f"- 缓存复用：是（源审查批次 `{(review.get('meta') or {}).get('cached_from')}`）")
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
    lines.append(f"- 风险数量：高风险 {risk['high']} / 中风险 {risk['medium']} / 低风险 {risk['low']}")
    lines.append(
        f"- 人工复核：已接受 {decisions['accepted']} / 已驳回 {decisions['rejected']} / 待复核 {decisions['pending']}"
    )
    if review.get("warning"):
        lines.append(f"- 运行提示：{review['warning']}")
    entities = detail.get("entities") or {}
    if entities.get("parties") or entities.get("amounts") or entities.get("percentages"):
        lines.append("")
        lines.append("### 关键信息抽取")
        lines.append("")
        parties = entities.get("parties") or {}
        if parties:
            lines.append(f"- 当事人：甲方 {parties.get('party_a') or '-'}；乙方 {parties.get('party_b') or '-'}")
        amounts = [item.get("raw") for item in entities.get("amounts") or []][:5]
        if amounts:
            lines.append(f"- 金额：{'、'.join(str(a) for a in amounts)}")
        percentages = [item.get("raw") for item in entities.get("percentages") or []][:8]
        if percentages:
            lines.append(f"- 比例：{'、'.join(str(p) for p in percentages)}")
        if entities.get("dates"):
            lines.append(f"- 日期：{'、'.join(entities['dates'][:6])}")
        if entities.get("dispute_forums"):
            lines.append(f"- 争议机构：{'；'.join(entities['dispute_forums'])}")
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
            lines.append(
                f"- 修订动作：{ACTION_LABELS.get(finding.get('action') or 'comment', finding.get('action'))}"
                f" · 谈判优先级：{TIER_LABELS.get(finding.get('negotiation_tier') or 'tradeable')}"
            )
            if finding.get("replacement_text"):
                lines.append("- 建议改写/新增文本：")
                lines.append("")
                lines.append(f"> {finding['replacement_text']}")
                lines.append("")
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
    lines.append("本报告不构成对合同效力、可执行性或商业决策的保证；缺失条款由关键词/条款清单结构化检查产生，一致性提示由确定性规则产生，语义风险由 LLM 结合规则库给出并经独立校验过滤，均可能漏报或误报，需法务复核。")
    return "\n".join(lines) + "\n"
