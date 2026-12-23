import pytest

from app.errors import FileTooLarge, UnprocessableDocument, UnsupportedFileType
from app.services.extraction import extract_text, normalize_text
from app.services.hashing import content_hash
from tests.conftest import make_docx, make_pdf

LIMITS = {"max_bytes": 1_000_000, "max_chars": 10_000}


def test_plain_text():
    result = extract_text(b"Hello world.\r\nSecond line.", "notes.txt", "text/plain", **LIMITS)
    assert result.text == "Hello world.\nSecond line."
    assert result.mime_type == "text/plain"
    assert result.size_bytes == 26


def test_markdown_with_generic_content_type():
    result = extract_text(b"# Title\n\nBody", "README.md", "application/octet-stream", **LIMITS)
    assert result.text == "# Title\n\nBody"
    assert result.mime_type == "text/markdown"


def test_utf8_bom_is_stripped():
    result = extract_text("\ufeffcafé".encode("utf-8"), "a.txt", None, **LIMITS)
    assert result.text == "café"


def test_pdf(sample_text):
    result = extract_text(make_pdf(sample_text), "report.pdf", "application/pdf", **LIMITS)
    assert "Redis is an in-memory data store" in result.text
    assert result.mime_type == "application/pdf"


def test_docx(sample_text):
    data = make_docx(sample_text)
    result = extract_text(data, "report.docx", "application/octet-stream", **LIMITS)
    assert result.text == sample_text


def test_same_text_in_different_formats_hashes_the_same(sample_text):
    from_txt = extract_text(sample_text.encode(), "a.txt", None, **LIMITS).text
    from_pdf = extract_text(make_pdf(sample_text), "a.pdf", None, **LIMITS).text
    from_docx = extract_text(make_docx(sample_text), "a.docx", None, **LIMITS).text
    assert content_hash(from_txt) == content_hash(from_pdf) == content_hash(from_docx)


@pytest.mark.parametrize("filename", ["virus.exe", "image.png", "noextension"])
def test_unsupported_extension(filename):
    with pytest.raises(UnsupportedFileType):
        extract_text(b"data", filename, None, **LIMITS)


def test_content_type_must_match_extension():
    with pytest.raises(UnsupportedFileType):
        extract_text(b"hello", "notes.txt", "image/png", **LIMITS)


def test_renamed_binary_is_rejected():
    with pytest.raises(UnsupportedFileType):
        extract_text(b"not really a pdf", "fake.pdf", "application/pdf", **LIMITS)
    with pytest.raises(UnsupportedFileType):
        extract_text(b"not a zip", "fake.docx", None, **LIMITS)


def test_corrupt_pdf_is_unprocessable():
    with pytest.raises(UnprocessableDocument):
        extract_text(b"%PDF-1.4 garbage garbage", "broken.pdf", None, **LIMITS)


def test_empty_file():
    with pytest.raises(UnprocessableDocument, match="empty"):
        extract_text(b"", "empty.txt", None, **LIMITS)


def test_whitespace_only_file():
    with pytest.raises(UnprocessableDocument, match="No text"):
        extract_text(b"  \n\n\t ", "blank.txt", None, **LIMITS)


def test_non_utf8_text():
    with pytest.raises(UnprocessableDocument, match="UTF-8"):
        extract_text("café".encode("latin-1"), "a.txt", None, **LIMITS)


def test_too_large():
    with pytest.raises(FileTooLarge):
        extract_text(b"x" * 101, "a.txt", None, max_bytes=100, max_chars=1000)


def test_too_many_characters():
    with pytest.raises(UnprocessableDocument, match="exceeds"):
        extract_text(b"x" * 50, "a.txt", None, max_bytes=100, max_chars=10)


def test_normalize_text_collapses_blank_lines():
    assert normalize_text("a  \n\n\n\n b\r\nc\x00") == "a\n\n b\nc"
