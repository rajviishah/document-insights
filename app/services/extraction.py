"""Turns an uploaded file into plain text.

The file extension picks the parser; the declared content type and the file's
leading bytes have to agree with it, so a renamed binary doesn't get fed to the
wrong parser.
"""

import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import PurePath

import docx
from docx.opc.exceptions import PackageNotFoundError
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from app.errors import FileTooLarge, UnprocessableDocument, UnsupportedFileType

GENERIC_CONTENT_TYPES = {"", "application/octet-stream"}

ALLOWED_CONTENT_TYPES = {
    ".txt": {"text/plain"},
    ".md": {"text/markdown", "text/x-markdown", "text/plain"},
    ".pdf": {"application/pdf", "application/x-pdf"},
    ".docx": {"application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
}

CANONICAL_CONTENT_TYPE = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}

SUPPORTED_EXTENSIONS = tuple(ALLOWED_CONTENT_TYPES)


@dataclass(frozen=True)
class ExtractedText:
    text: str
    filename: str
    mime_type: str
    size_bytes: int


def extract_text(
    data: bytes,
    filename: str,
    content_type: str | None,
    *,
    max_bytes: int,
    max_chars: int,
) -> ExtractedText:
    """Synchronous and CPU-bound for PDFs; call it via asyncio.to_thread."""
    if len(data) > max_bytes:
        raise FileTooLarge(f"File exceeds the {max_bytes} byte limit")
    if not data:
        raise UnprocessableDocument("Uploaded file is empty")

    ext = PurePath(filename).suffix.lower()
    if ext not in ALLOWED_CONTENT_TYPES:
        raise UnsupportedFileType(
            f"Unsupported file type '{ext or filename}'",
            details={"supported": list(SUPPORTED_EXTENSIONS)},
        )

    mime = (content_type or "").split(";")[0].strip().lower()
    if mime not in GENERIC_CONTENT_TYPES and mime not in ALLOWED_CONTENT_TYPES[ext]:
        raise UnsupportedFileType(f"Content type '{mime}' does not match a {ext} file")

    if ext == ".pdf":
        text = _from_pdf(data)
    elif ext == ".docx":
        text = _from_docx(data)
    else:
        text = _from_text(data)

    text = normalize_text(text)
    if not text:
        raise UnprocessableDocument("No text could be extracted from the file")
    if len(text) > max_chars:
        raise UnprocessableDocument(f"Extracted text exceeds {max_chars} characters")

    return ExtractedText(
        text=text,
        filename=filename,
        mime_type=CANONICAL_CONTENT_TYPE[ext],
        size_bytes=len(data),
    )


def normalize_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    lines = [line.rstrip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _from_text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise UnprocessableDocument("Text files must be UTF-8 encoded") from exc


def _from_pdf(data: bytes) -> str:
    if not data.startswith(b"%PDF-"):
        raise UnsupportedFileType("File does not look like a PDF")
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise UnprocessableDocument("Encrypted PDFs are not supported")
        return "\n\n".join(page.extract_text() or "" for page in reader.pages)
    except PyPdfError as exc:
        raise UnprocessableDocument("Could not read the PDF") from exc


def _from_docx(data: bytes) -> str:
    if not data.startswith(b"PK\x03\x04"):
        raise UnsupportedFileType("File does not look like a .docx document")
    try:
        document = docx.Document(io.BytesIO(data))
    except (PackageNotFoundError, zipfile.BadZipFile, KeyError, ValueError) as exc:
        raise UnprocessableDocument("Could not read the .docx document") from exc

    parts = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts.append("\t".join(cell.text for cell in row.cells))
    return "\n".join(parts)
