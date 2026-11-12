"""Bounded, local extraction of text from media bytes."""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import mimetypes
import re
from typing import Any

import fitz
from docx import Document
from openpyxl import load_workbook
from pptx import Presentation


DEFAULT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_TEXT_CHARS = 100_000
UNSUPPORTED_PREFIXES = ("image/", "audio/", "video/")
UNSUPPORTED_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg",
    ".mp3", ".wav", ".ogg", ".m4a", ".mp4", ".mov", ".avi", ".mkv",
}


@dataclass(frozen=True)
class ExtractedMediaText:
    mxc: str
    mime_type: str | None
    filename: str | None
    extraction_method: str
    text: str
    truncated: bool
    metadata: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "mxc": self.mxc,
            "mime_type": self.mime_type,
            "filename": self.filename,
            "extraction_method": self.extraction_method,
            "text": self.text,
            "truncated": self.truncated,
            **self.metadata,
        }


def extract_media_text(
    data: bytes,
    *,
    mxc: str,
    mime_type: str | None,
    filename: str | None,
    max_text_chars: int = DEFAULT_MAX_TEXT_CHARS,
) -> ExtractedMediaText:
    """Extract text without OCR; unsupported/binary content returns empty text."""
    if max_text_chars < 1:
        raise ValueError("max_text_chars muss mindestens 1 sein.")

    normalized_mime = (mime_type or "").split(";", 1)[0].strip().lower() or None
    extension = _extension(filename)
    if (
        normalized_mime and normalized_mime.startswith(UNSUPPORTED_PREFIXES)
    ) or extension in UNSUPPORTED_EXTENSIONS:
        return _result(
            mxc, normalized_mime, filename, "unsupported_media", "", False,
            {"reason": "Bilder, Audio und Video werden nicht verarbeitet."},
        )

    if extension == ".pdf" or normalized_mime == "application/pdf":
        text, metadata = _pdf(data)
        return _limited_result(
            mxc, normalized_mime, filename, "pdf_text", text, metadata, max_text_chars
        )
    if extension == ".docx" or normalized_mime == (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    ):
        text = _docx(data)
        return _limited_result(
            mxc, normalized_mime, filename, "docx_text", text, {}, max_text_chars
        )
    if extension == ".xlsx" or normalized_mime == (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    ):
        text, metadata = _xlsx(data)
        return _limited_result(
            mxc, normalized_mime, filename, "xlsx_text", text, metadata, max_text_chars
        )
    if extension == ".pptx" or normalized_mime == (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    ):
        text, metadata = _pptx(data)
        return _limited_result(
            mxc, normalized_mime, filename, "pptx_text", text, metadata, max_text_chars
        )

    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return _result(
            mxc, normalized_mime, filename, "unsupported_binary", "", False,
            {"reason": "Unbekanntes Format ist nicht als UTF-8 lesbar."},
        )
    return _limited_result(
        mxc, normalized_mime, filename, "utf8_text", text, {}, max_text_chars
    )


def _extension(filename: str | None) -> str:
    return (("." + filename.rsplit(".", 1)[1]) if filename and "." in filename else "").lower()


def _limited_result(
    mxc: str,
    mime_type: str | None,
    filename: str | None,
    method: str,
    text: str,
    metadata: dict[str, Any],
    max_text_chars: int,
) -> ExtractedMediaText:
    truncated = len(text) > max_text_chars
    return _result(
        mxc, mime_type, filename, method,
        text[:max_text_chars] if truncated else text,
        truncated, metadata,
    )


def _result(
    mxc: str,
    mime_type: str | None,
    filename: str | None,
    method: str,
    text: str,
    truncated: bool,
    metadata: dict[str, Any],
) -> ExtractedMediaText:
    return ExtractedMediaText(
        mxc=mxc,
        mime_type=mime_type,
        filename=filename,
        extraction_method=method,
        text=text,
        truncated=truncated,
        metadata=metadata,
    )


def _pdf(data: bytes) -> tuple[str, dict[str, Any]]:
    with fitz.open(stream=data, filetype="pdf") as document:
        pages = [page.get_text("text") for page in document]
        return "\n\n".join(pages), {"pages": len(pages)}


def _docx(data: bytes) -> str:
    document = Document(BytesIO(data))
    parts = [paragraph.text for paragraph in document.paragraphs if paragraph.text]
    for table in document.tables:
        parts.append("\n".join("\t".join(cell.text for cell in row.cells) for row in table.rows))
    return "\n\n".join(parts)


def _xlsx(data: bytes) -> tuple[str, dict[str, Any]]:
    workbook = load_workbook(BytesIO(data), read_only=True, data_only=True)
    parts: list[str] = []
    try:
        for sheet in workbook.worksheets:
            parts.append(f"[Sheet: {sheet.title}]")
            for row in sheet.iter_rows(values_only=True):
                parts.append("\t".join("" if value is None else str(value) for value in row))
    finally:
        workbook.close()
    return "\n".join(parts), {"sheets": workbook.sheetnames}


def _pptx(data: bytes) -> tuple[str, dict[str, Any]]:
    presentation = Presentation(BytesIO(data))
    parts: list[str] = []
    for index, slide in enumerate(presentation.slides, start=1):
        parts.append(f"[Slide {index}]")
        for shape in slide.shapes:
            if hasattr(shape, "text") and shape.text:
                parts.append(shape.text)
    return "\n".join(parts), {"slides": len(presentation.slides)}
