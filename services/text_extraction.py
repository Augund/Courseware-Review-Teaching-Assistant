"""课件文本抽取（PDF / DOCX / PPTX / TXT / MD）。

这段逻辑原先内联在 app.py 的上传回调里。第三阶段需要它被 Flow 复用，
所以抽成独立模块；app.py 本轮不做改动（第四阶段再切过来），
因此不影响已经跑通的 UI。
"""

from __future__ import annotations

import io
import logging

from database.supabase_client import ValidationError

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = ("pdf", "docx", "pptx", "txt", "md")

#: 抽取结果上限，避免超长文本撑爆上下文与数据库字段
MAX_EXTRACT_CHARS = 200_000


def extract_text(filename: str, data: bytes) -> str:
    """按扩展名抽取纯文本。"""
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "").lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValidationError(f"不支持的文件类型：.{ext}")
    if not data:
        raise ValidationError("文件内容为空")

    if ext == "pdf":
        text = _extract_pdf(data)
    elif ext == "docx":
        text = _extract_docx(data)
    elif ext == "pptx":
        text = _extract_pptx(data)
    else:
        text = _decode_text(data)

    text = (text or "").strip()
    if len(text) > MAX_EXTRACT_CHARS:
        text = text[:MAX_EXTRACT_CHARS]
    return text


def _extract_pdf(data: bytes) -> str:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    chunks: list[str] = []
    for page in reader.pages:
        page_text = page.extract_text() or ""
        if page_text.strip():
            chunks.append(page_text)
    return "\n".join(chunks)


def _extract_docx(data: bytes) -> str:
    from docx import Document

    document = Document(io.BytesIO(data))
    lines = [paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()]
    # 表格里的文字也常常是考点
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells:
                lines.append(" | ".join(cells))
    return "\n".join(lines)


def _extract_pptx(data: bytes) -> str:
    from pptx import Presentation

    presentation = Presentation(io.BytesIO(data))
    chunks: list[str] = []
    for index, slide in enumerate(presentation.slides, start=1):
        chunks.append(f"\n--- 第 {index} 页 ---")
        for shape in slide.shapes:
            if hasattr(shape, "text") and shape.text.strip():
                chunks.append(shape.text.strip())
    return "\n".join(chunks)


def _decode_text(data: bytes) -> str:
    for encoding in ("utf-8", "utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


__all__ = ["MAX_EXTRACT_CHARS", "SUPPORTED_EXTENSIONS", "extract_text"]
