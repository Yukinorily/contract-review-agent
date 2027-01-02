"""Sentence-aware chunking with overlap, keeping page/section metadata."""
from __future__ import annotations

from dataclasses import dataclass

from .text import normalize_text, split_sentences


@dataclass
class ChunkDraft:
    text: str
    page: int | None = None
    section: str | None = None
    section_path: str | None = None
    # v1.5: index of the parent chunk this draft belongs to (None = page-level cut)
    parent_index: int | None = None


def _flush(buffer: list[str]) -> str:
    return "".join(buffer).strip()


def chunk_text(
    text: str,
    *,
    page: int | None = None,
    section: str | None = None,
    section_path: str | None = None,
    chunk_size: int = 450,
    overlap: int = 60,
) -> list[ChunkDraft]:
    """Pack sentences into chunks of about ``chunk_size`` characters.

    Chunks never cross a page/section boundary passed in by the parser, so a
    citation always points at one page/section.
    """
    text = normalize_text(text)
    if not text:
        return []

    overlap = min(max(0, overlap), max(0, chunk_size - 50))
    sentences = split_sentences(text)
    chunks: list[ChunkDraft] = []
    current: list[str] = []
    current_len = 0

    def emit() -> None:
        nonlocal current, current_len
        content = _flush(current)
        if content:
            chunks.append(ChunkDraft(text=content, page=page, section=section, section_path=section_path))
        # keep trailing sentences (up to `overlap` chars) for context continuity
        while current and current_len > overlap:
            removed = current.pop(0)
            current_len -= len(removed)

    for sentence in sentences:
        if len(sentence) > chunk_size:
            if current:
                emit()
            step = max(1, chunk_size - overlap)
            for start in range(0, len(sentence), step):
                piece = sentence[start : start + chunk_size].strip()
                if piece:
                    chunks.append(ChunkDraft(text=piece, page=page, section=section, section_path=section_path))
                if start + chunk_size >= len(sentence):
                    break
            continue

        if current and current_len + len(sentence) > chunk_size:
            emit()
        current.append(sentence)
        current_len += len(sentence)

    tail = _flush(current)
    if tail and (not chunks or chunks[-1].text != tail):
        chunks.append(ChunkDraft(text=tail, page=page, section=section, section_path=section_path))
    return chunks
