"""Tokenization helpers shared by BM25 and the local hashed vector channel.

This implementation deliberately avoids a tokenizer dependency:
- ASCII words / numbers -> lowercase tokens
- CJK runs -> character bigrams (single CJK chars kept only for 1-char runs)
That is enough for a small Chinese + English enterprise corpus demo.
"""
from __future__ import annotations

import re

_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]+|[A-Za-z0-9]+")
_CJK_RE = re.compile(r"^[\u4e00-\u9fff]+$")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;])\s*|\n+")


def tokenize(text: str) -> list[str]:
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(text.lower()):
        piece = match.group(0)
        if _CJK_RE.match(piece):
            if len(piece) == 1:
                tokens.append(piece)
            else:
                tokens.extend(piece[i : i + 2] for i in range(len(piece) - 1))
        else:
            tokens.append(piece)
    return tokens


def normalize_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = text.replace("\u00a0", " ").replace("\u3000", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def split_sentences(text: str) -> list[str]:
    parts = [part.strip() for part in _SENTENCE_SPLIT_RE.split(normalize_text(text))]
    return [part for part in parts if part]
