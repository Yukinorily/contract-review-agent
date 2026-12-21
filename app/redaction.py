"""Reversible PII redaction for text sent to external LLM providers.

Only a small set of high-confidence identifiers is masked (ID numbers, bank
card / account numbers, mobile numbers, email addresses). Each masked span is
replaced with a stable token such as ``[PII_1]``; after the LLM responds, the
tokens are restored in quotes / summaries / replacement text before verbatim
grounding, so the stored contract and findings always keep the original text.

This is a heuristic privacy helper, not a compliance guarantee: names, company
names, addresses and free-form secrets are not detected.
"""
from __future__ import annotations

import re

_TOKEN_RE = re.compile(r"\[\s*PII_(\d+)\s*\]")

# Order matters: longer / more specific patterns first.
_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("EMAIL", re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![A-Za-z0-9.-])")),
    # Mainland China resident ID number (18 digits, last may be X)
    ("ID_NUMBER", re.compile(r"(?<![0-9Xx])[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?![0-9Xx])")),
    # Bank card / account number 16-19 digits
    ("BANK_ACCOUNT", re.compile(r"(?<!\d)[1-9]\d{15,18}(?!\d)")),
    # Mainland mobile phone
    ("MOBILE", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
]


def redact(text: str) -> tuple[str, dict[str, str], int]:
    """Return ``(masked_text, token_to_original, count)``."""
    if not text:
        return text or "", {}, 0
    mapping: dict[str, str] = {}
    counter = 0
    result = text
    for _label, pattern in _PATTERNS:
        def _replace(match: re.Match, result=result) -> str:  # type: ignore[misc]
            nonlocal counter
            counter += 1
            token = f"[PII_{counter}]"
            mapping[token] = match.group(0)
            return token

        # scan left-to-right on the current string; re.sub handles non-overlap
        result = pattern.sub(_replace, result)
    return result, mapping, counter


def restore(text: str, mapping: dict[str, str]) -> str:
    """Replace masked tokens back with their original values (tolerant to spaces)."""
    if not text or not mapping:
        return text or ""
    return _TOKEN_RE.sub(lambda m: mapping.get(f"[PII_{m.group(1)}]", m.group(0)), text)


def redact_clauses(clauses: list[dict]) -> tuple[list[dict], dict[str, str], int]:
    """Mask clause content while preserving ids/metadata; returns masked copies + mapping."""
    full_mapping: dict[str, str] = {}
    total = 0
    masked: list[dict] = []
    for clause in clauses:
        text, mapping, count = redact(clause.get("content") or "")
        if count:
            # Re-key tokens across clauses to keep them unique within the prompt
            remapped: dict[str, str] = {}
            new_text = text
            for old_token, original in mapping.items():
                total += 1
                new_token = f"[PII_{total}]"
                new_text = new_text.replace(old_token, new_token)
                remapped[new_token] = original
            full_mapping.update(remapped)
            text = new_text
        copy = dict(clause)
        copy["content"] = text
        masked.append(copy)
    return masked, full_mapping, total
