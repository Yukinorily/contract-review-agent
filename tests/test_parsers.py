from io import BytesIO
import zipfile
from xml.sax.saxutils import escape

from app.parsers import parse_document

WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def make_docx() -> bytes:
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{WORD_NS}"><w:body>'
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>年假制度</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>员工每年享有 10 天年假。</w:t></w:r></w:p>'
        '<w:tbl><w:tr>'
        '<w:tc><w:p><w:r><w:t>职级</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>天数</w:t></w:r></w:p></w:tc>'
        '</w:tr></w:tbl>'
        '</w:body></w:document>'
    )
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", xml.encode("utf-8"))
    return buffer.getvalue()


def test_parse_markdown_sections():
    data = "# 标题\n\n正文一。\n\n## 小节\n\n正文二。".encode("utf-8")
    pages = parse_document("policy.md", data)
    assert [page.section for page in pages] == ["标题", "小节"]
    assert "正文一" in pages[0].text and "正文二" in pages[1].text


def test_parse_docx_keeps_headings_and_tables():
    pages = parse_document("policy.docx", make_docx())
    sections = [page.section for page in pages]
    assert "年假制度" in sections and "表格" in sections
    assert any("员工每年享有 10 天年假" in page.text for page in pages)
    assert any("职级 | 天数" in page.text for page in pages)


def test_parse_document_rejects_unsupported_and_blank():
    try:
        parse_document("bad.exe", b"data")
        raise AssertionError("should reject unsupported extension")
    except ValueError as exc:
        assert "不支持的文件类型" in str(exc)

    try:
        parse_document("blank.txt", b"  \n ")
        raise AssertionError("should reject blank document")
    except ValueError as exc:
        assert "未从文档中解析出文本" in str(exc)

    try:
        parse_document("broken.docx", b"not a zip")
        raise AssertionError("should reject broken docx")
    except ValueError as exc:
        assert "DOCX 解析失败" in str(exc)


def test_parse_pdf_bytes_minimal(tmp_path=None):
    # Build a minimal one-page PDF containing text, then parse it with pypdf.
    stream = b"BT /F1 12 Tf 20 100 Td (Hello PDF Demo) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 144] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf.extend(f"{number} 0 obj\n".encode() + body + b"\nendobj\n")
    xref_offset = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode()
    )
    pages = parse_document("sample.pdf", bytes(pdf))
    assert len(pages) == 1 and pages[0].page == 1
    assert "Hello PDF Demo" in pages[0].text
