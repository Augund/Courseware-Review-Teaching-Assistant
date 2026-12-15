"""Courseware text extraction (PDF / DOCX / PPTX / TXT / MD).

This logic was originally inlined in app.py's upload callback. Phase 3 needs it reusable by the Flow,
so it was extracted into its own module; app.py is unchanged this round (it switches over in Phase 4),
so the already-working UI is unaffected.
"""

from __future__ import annotations

import io
import logging

from database.supabase_client import ValidationError

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS = ("pdf", "docx", "pptx", "txt", "md")

#: Cap on the extracted result, to avoid overly long text blowing up the context and database fields
MAX_EXTRACT_CHARS = 200_000


def extract_text(filename: str, data: bytes) -> str:
    """Extract plain text by file extension."""
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "").lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise ValidationError(f"Unsupported file type: .{ext}")
    if not data:
        raise ValidationError("File content is empty")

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
    # Text in tables is often exam material too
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
        chunks.append(f"\n--- Page {index} ---")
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
