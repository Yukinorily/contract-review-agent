"""Build a Word document with native tracked changes (w:ins / w:del) from review findings.

Layout:
- title + disclaimer/statistics
- every contract clause as a paragraph; non-rejected findings with action
  replace/delete are rendered as Word tracked changes around the verbatim quote,
  replace also inserts replacement_text as an insertion;
- missing-clause / insert findings become inserted paragraphs at the end;
- comment-only findings (or replace findings without replacement text) are listed
  in an appendix as plain notes (they are not applied to the contract text).

This is a drafting aid, not a legal redline approved by counsel.
"""
from __future__ import annotations

import io
import itertools
from datetime import datetime, timezone

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

_rev_ids = itertools.count(9000)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_run(text: str, deleted: bool = False):
    run = OxmlElement("w:r")
    node = OxmlElement("w:delText" if deleted else "w:t")
    node.set(qn("xml:space"), "preserve")
    node.text = text
    run.append(node)
    return run


def _append_plain(paragraph, text: str) -> None:
    if text:
        paragraph._p.append(_make_run(text))


def _append_ins(paragraph, text: str, author: str, date: str) -> None:
    if not text:
        return
    ins = OxmlElement("w:ins")
    ins.set(qn("w:id"), str(next(_rev_ids)))
    ins.set(qn("w:author"), author[:60])
    ins.set(qn("w:date"), date)
    ins.append(_make_run(text))
    paragraph._p.append(ins)


def _append_del(paragraph, text: str, author: str, date: str) -> None:
    if not text:
        return
    delete = OxmlElement("w:del")
    delete.set(qn("w:id"), str(next(_rev_ids)))
    delete.set(qn("w:author"), author[:60])
    delete.set(qn("w:date"), date)
    delete.append(_make_run(text, deleted=True))
    paragraph._p.append(delete)


def _author_for(finding: dict) -> str:
    decision = finding.get("decision") or "pending"
    label = "已接受" if decision == "accepted" else "待复核"
    return f"AI合同初审·{label}"


def build_redline_docx(
    contract: dict,
    clauses: list[dict],
    findings: list[dict],
    *,
    include_pending: bool = True,
    only_accepted: bool = False,
) -> bytes:
    date = _now_iso()
    doc = Document()
    active: list[dict] = []
    for finding in findings:
        decision = finding.get("decision") or "pending"
        if decision == "rejected":
            continue
        if only_accepted and decision != "accepted":
            continue
        if decision == "pending" and not include_pending:
            continue
        active.append(finding)

    title = doc.add_paragraph()
    run = title.add_run(f"合同审查修订稿：{contract.get('filename', '')}")
    run.bold = True

    note = doc.add_paragraph()
    note.add_run(
        "本文件由 AI 初审辅助生成，修订以 Word 原生修订（tracked changes）显示，"
        "可在 Word 中逐条接受或拒绝；未生成原生修订的复核意见列于文末附录。不构成法律意见，须法务复核。"
    )
    applied = [
        item
        for item in active
        if item.get("action") in {"replace", "delete", "insert"}
        and (item.get("action") == "delete" or item.get("replacement_text"))
    ]
    stats = doc.add_paragraph()
    stats.add_run(
        f"本次纳入修订发现 {len(applied)} 条（已接受 {sum(1 for f in active if f.get('decision') == 'accepted')} / "
        f"待复核 {sum(1 for f in active if (f.get('decision') or 'pending') == 'pending')}）；"
        f"合同条款 {len(clauses)} 条；规则库 {contract.get('contract_type', '')}。"
    )

    # Index edits per clause
    edits_by_clause: dict[str, list[dict]] = {}
    inserts_by_clause: dict[str, list[dict]] = {}
    missing_inserts: list[dict] = []
    comments: list[dict] = []
    for finding in active:
        action = finding.get("action") or "comment"
        replacement = (finding.get("replacement_text") or "").strip()
        clause_id = finding.get("clause_id")
        if action == "insert":
            if clause_id:
                inserts_by_clause.setdefault(clause_id, []).append(finding)
            else:
                missing_inserts.append(finding)
            continue
        if action in {"replace", "delete"} and finding.get("quote") and (action == "delete" or replacement):
            if action == "replace" and not replacement:
                comments.append(finding)
                continue
            edits_by_clause.setdefault(clause_id or "", []).append(finding)
            continue
        comments.append(finding)

    for clause in clauses:
        paragraph = doc.add_paragraph()
        clause_id = clause.get("clause_id") or ""
        content = clause.get("content") or ""
        candidates = []
        for finding in edits_by_clause.get(clause_id, []):
            quote = finding.get("quote") or ""
            start = content.find(quote)
            if start < 0:
                comments.append(finding)
                continue
            candidates.append((start, start + len(quote), finding))
        candidates.sort(key=lambda item: (item[0], item[1]))
        selected: list[tuple[int, int, dict]] = []
        last_end = -1
        for start, end, finding in candidates:
            if start < last_end:
                comments.append(finding)  # overlapping revision cannot be applied cleanly
                continue
            selected.append((start, end, finding))
            last_end = end

        cursor = 0
        for start, end, finding in selected:
            if start > cursor:
                _append_plain(paragraph, content[cursor:start])
            author = _author_for(finding)
            _append_del(paragraph, content[start:end], author, date)
            if (finding.get("action") or "replace") == "replace":
                _append_ins(paragraph, (finding.get("replacement_text") or "").strip(), author, date)
            cursor = end
        if cursor < len(content):
            _append_plain(paragraph, content[cursor:])
        if not selected and not content:
            _append_plain(paragraph, "")
        for finding in inserts_by_clause.get(clause_id, []):
            replacement = (finding.get("replacement_text") or "").strip()
            if not replacement:
                comments.append(finding)
                continue
            _append_plain(paragraph, "\n")
            _append_ins(
                paragraph,
                f"【建议新增·{finding.get('rule_id') or ''}】{replacement}",
                _author_for(finding),
                date,
            )

    if missing_inserts:
        heading = doc.add_paragraph()
        heading_run = heading.add_run("建议新增条款（缺失项）")
        heading_run.bold = True
        for finding in missing_inserts:
            replacement = (finding.get("replacement_text") or finding.get("suggestion") or "").strip()
            if not replacement:
                comments.append(finding)
                continue
            paragraph = doc.add_paragraph()
            _append_ins(
                paragraph,
                f"【建议新增·{finding.get('rule_id') or ''} {finding.get('rule_title') or ''}】{replacement}",
                _author_for(finding),
                date,
            )

    if comments:
        heading = doc.add_paragraph()
        heading_run = heading.add_run("附录：批注类建议（未直接修改正文）")
        heading_run.bold = True
        for finding in comments:
            paragraph = doc.add_paragraph()
            paragraph.add_run(
                f"[{finding.get('severity', 'medium')}] {finding.get('rule_id', '')} {finding.get('rule_title', '')}"
                f"（{finding.get('clause_id') or '全文'}，{finding.get('decision') or 'pending'}）："
            )
            if finding.get("quote"):
                paragraph.add_run(f"原文「{finding['quote'][:160]}」；")
            paragraph.add_run(
                f"问题：{finding.get('issue') or ''}；建议：{finding.get('suggestion') or ''}"
            )

    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()
