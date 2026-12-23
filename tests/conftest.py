import io
import os

import pytest

# Keep test output readable and make sure nothing picks up a developer's local .env.
os.environ.setdefault("LOG_JSON", "false")
os.environ.setdefault("LOG_LEVEL", "WARNING")


def make_pdf(text: str) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    pdf = canvas.Canvas(buf, pagesize=A4)
    y = 800
    for line in text.splitlines():
        pdf.drawString(50, y, line)
        y -= 16
    pdf.save()
    return buf.getvalue()


def make_docx(text: str) -> bytes:
    import docx

    document = docx.Document()
    for paragraph in text.split("\n"):
        document.add_paragraph(paragraph)
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


@pytest.fixture
def sample_text() -> str:
    return (
        "Redis is an in-memory data store. It is often used as a cache.\n"
        "MongoDB stores documents as BSON. Indexes keep queries fast.\n"
        "Background workers process jobs asynchronously."
    )
