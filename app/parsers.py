"""Document parsers: txt / md / pdf / docx -> pages with metadata."""
from __future__ import annotations

import re
import zipfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree as ET

SUPPORTED_EXTENSIONS = {".txt", ".md", ".markdown", ".pdf", ".docx"}


@dataclass
class ParsedPage:
    text: str
    page: int | None = None
    section: str | None = None
    # v1.4 P1-2: heading breadcrumb such as "制度 / 年假 / 申请流程" (md/docx only)
    section_path: str | None = None


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="ignore")


def _parse_markdown(text: str) -> list[ParsedPage]:
    pages: list[ParsedPage] = []
    title: str | None = None
    heading_stack: list[tuple[int, str]] = []
    buffer: list[str] = []

    def current_path() -> str:
        return " / ".join(name for _, name in heading_stack) if heading_stack else None  # type: ignore[return-value]

    def flush() -> None:
        content = "\n".join(buffer).strip()
        if content:
            pages.append(ParsedPage(text=content, section=title, section_path=current_path()))
        buffer.clear()

    for line in text.splitlines():
        heading = re.match(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if heading:
            flush()
            level = len(heading.group(1))
            title = heading.group(2).strip()
            # pop shallower-or-equal levels so the stack mirrors document nesting
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, title))
        else:
            buffer.append(line)
    flush()
    return pages


def _parse_pdf(data: bytes) -> list[ParsedPage]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - dependency is in requirements.txt
        raise ValueError("缺少 pypdf 依赖，无法解析 PDF") from exc
    try:
        reader = PdfReader(BytesIO(data))
        pages: list[ParsedPage] = []
        for number, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            if text:
                pages.append(ParsedPage(text=text, page=number))
        return pages
    except Exception as exc:
        raise ValueError(f"PDF 解析失败：{type(exc).__name__}") from exc


def _heading_level(style: str) -> int | None:
    """Heading1..Heading6 -> 1..6; None when the style is not a heading."""
    lowered = (style or "").lower()
    if lowered.startswith("heading"):
        tail = lowered[len("heading"):]
        if tail.isdigit() and 1 <= int(tail) <= 6:
            return int(tail)
    return None


def _parse_docx(data: bytes) -> list[ParsedPage]:
    """Parse DOCX with stdlib zipfile + XML (no lxml / python-docx dependency)."""
    try:
        with zipfile.ZipFile(BytesIO(data)) as archive:
            document_xml = archive.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise ValueError(f"DOCX 解析失败：{type(exc).__name__}") from exc

    word_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    ns = {"w": word_ns}
    try:
        root = ET.fromstring(document_xml)
    except ET.ParseError as exc:
        raise ValueError("DOCX 解析失败：document.xml 格式异常") from exc
    body = root.find("w:body", ns)
    if body is None:
        raise ValueError("DOCX 解析失败：缺少正文")

    def paragraph_text(paragraph: ET.Element) -> str:
        return "".join(node.text or "" for node in paragraph.findall(".//w:t", ns)).strip()

    pages: list[ParsedPage] = []
    title: str | None = None
    heading_stack: list[tuple[int, str]] = []
    buffer: list[str] = []

    def current_path() -> str | None:
        return " / ".join(name for _, name in heading_stack) if heading_stack else None

    def flush() -> None:
        content = "\n".join(buffer).strip()
        if content:
            pages.append(ParsedPage(text=content, section=title, section_path=current_path()))
        buffer.clear()

    for child in list(body):
        local_name = child.tag.rsplit("}", 1)[-1]
        if local_name == "p":
            text = paragraph_text(child)
            if not text:
                continue
            style_element = child.find("./w:pPr/w:pStyle", ns)
            style = style_element.get(f"{{{word_ns}}}val", "") if style_element is not None else ""
            level = _heading_level(style)
            if level is not None:
                flush()
                title = text
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                heading_stack.append((level, title))
            else:
                buffer.append(text)
        elif local_name == "tbl":
            flush()
            table_lines: list[str] = []
            for row in child.findall("./w:tr", ns):
                cells = [
                    " ".join(paragraph_text(p) for p in cell.findall("./w:p", ns)).strip()
                    for cell in row.findall("./w:tc", ns)
                ]
                if any(cells):
                    table_lines.append(" | ".join(cells))
            if table_lines:
                pages.append(
                    ParsedPage(text="\n".join(table_lines), section="表格", section_path=current_path())
                )
    flush()
    return pages


def parse_document(filename: str, data: bytes) -> list[ParsedPage]:
    suffix = Path(filename).suffix.lower()
    if suffix not in SUPPORTED_EXTENSIONS:
        supported = "、".join(sorted(SUPPORTED_EXTENSIONS))
        raise ValueError(f"不支持的文件类型 {suffix or '(无扩展名)'}；当前支持：{supported}")

    if suffix in {".md", ".markdown"}:
        pages = _parse_markdown(_decode_text(data))
    elif suffix == ".pdf":
        pages = _parse_pdf(data)
    elif suffix == ".docx":
        pages = _parse_docx(data)
    else:
        pages = [ParsedPage(text=_decode_text(data))]

    if not any(page.text.strip() for page in pages):
        raise ValueError("未从文档中解析出文本（可能是扫描件或空文档，当前版本暂不支持 OCR）")
    return pages
