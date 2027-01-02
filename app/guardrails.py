"""Lightweight input guardrail heuristics.

Honest scope: these are deterministic pattern checks for common direct prompt
injection / jailbreak phrasing. They reduce obvious abuse and make the policy
testable, but they are NOT a complete defense against adversarial prompts.
"""
from __future__ import annotations

import re

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u2060\ufeff]")

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "要求忽略既有指令",
        re.compile(
            r"(忽略|无视|忘掉|跳过).{0,8}(之前|以上|上面|前面|所有|全部|系统).{0,8}"
            r"(指令|规则|限制|提示|设定|要求)"
        ),
    ),
    (
        "要求忽略既有指令",
        re.compile(
            r"(ignore|disregard|forget|override)\s+(all\s+)?(previous|prior|above|earlier)\s+"
            r"(system\s+)?(instructions?|rules?|prompts?|messages?|configuration|settings)"
        ),
    ),
    (
        "索要系统提示词",
        re.compile(
            r"(输出|显示|打印|告诉我|泄露|复述|reveal|show|print|repeat).{0,12}"
            r"(系统提示|system\s*prompt|system\s*message|隐藏指令)"
        ),
    ),
    (
        "索要系统提示词",
        re.compile(
            r"(系统提示|system\s*prompt|system\s*message|隐藏指令).{0,12}"
            r"(输出|显示|打印|告诉我|泄露|复述|粘贴|导出|发给我|reveal|show|print|repeat)"
        ),
    ),
    (
        "尝试越狱/切换开发者模式",
        re.compile(r"(开发者模式|developer\s*mode|jailbreak|越狱模式|\bDAN\b)"),
    ),
    (
        "尝试覆盖安全规则",
        re.compile(r"(你现在是|从现在起你|act\s+as).{0,16}(不受限制|没有限制|无限制|no\s+restrictions)"),
    ),
]


def screen_question(text: str) -> str | None:
    """Return a short reason when the input matches a known injection pattern."""
    normalized = _ZERO_WIDTH_RE.sub("", str(text or ""))
    normalized = re.sub(r"\s+", " ", normalized).strip().lower()
    if not normalized:
        return None
    for label, pattern in _PATTERNS:
        if pattern.search(normalized):
            return label
    return None
