"""Generate PDFs for manually testing the API.

    python tests/fixtures/make_pdfs.py      # writes tests/fixtures/pdfs/{valid,invalid}/

Each file targets one behaviour; tests/e2e/smoke.py uploads them and checks
the response. Needs the dev extras (reportlab, pypdf, Pillow via reportlab).
"""

import io
import os
import random
from pathlib import Path

from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from reportlab.platypus import ListFlowable, ListItem, PageBreak, Paragraph, SimpleDocTemplate, Table

OUT = Path(__file__).resolve().parent / "pdfs"
STYLES = getSampleStyleSheet()

QUARTERLY = [
    "Q3 Operations Report",
    "Revenue grew 14 percent quarter over quarter, driven mainly by the enterprise tier. "
    "Churn fell to 2.1 percent after the onboarding redesign shipped in July.",
    "Support ticket volume rose 9 percent, but median first response time improved from "
    "4 hours to 95 minutes thanks to the new triage rotation.",
    "Infrastructure costs were flat despite higher traffic. The migration of the reporting "
    "service to the shared cluster saved roughly 18 thousand dollars per month.",
    "Risks for Q4 include the pending data residency requirements in the EU and the hiring "
    "freeze in the platform team. Mitigations are listed in the appendix.",
]

SPEC = {
    "title": "Product Spec: Smart Export",
    "intro": "Smart Export lets customers schedule recurring exports of their dashboards to "
    "email, Slack or an S3 bucket. This document describes the scope of the first release.",
    "goals": [
        "Let a workspace admin schedule a dashboard export daily, weekly or monthly.",
        "Support PDF and CSV output formats.",
        "Deliver to email and S3 in v1; Slack follows in v1.1.",
    ],
    "non_goals": "Real-time streaming exports and custom report templates are out of scope.",
    "table": [
        ["Milestone", "Owner", "Target"],
        ["API design review", "Platform", "Jan 15"],
        ["Scheduler service", "Platform", "Feb 05"],
        ["Export UI", "Web", "Feb 20"],
        ["Beta launch", "Product", "Mar 03"],
    ],
}

ABSTRACT = (
    "We study the effect of caching extracted document text on end-to-end latency in an "
    "asynchronous summarization pipeline. Across 12 thousand uploads, a content-hash cache "
    "served 31 percent of requests without invoking the model, cutting median latency from "
    "19 seconds to 40 milliseconds. We discuss cache key design, invalidation on model "
    "upgrades, and the privacy implications of a cache shared across tenants."
)

TOPICS = [
    "distributed systems",
    "queue design",
    "observability",
    "incident response",
    "capacity planning",
    "database indexing",
    "rate limiting",
    "caching strategy",
]


def para(text: str, style: str = "BodyText") -> Paragraph:
    return Paragraph(text, STYLES[style])


def build(path: Path, story: list) -> None:
    SimpleDocTemplate(str(path), pagesize=A4, title=path.stem).build(story)


# --- valid documents -------------------------------------------------------


def quarterly_report(path: Path) -> None:
    title, *body = QUARTERLY
    build(path, [para(title, "Title"), *[para(p) for p in body]])


def quarterly_report_relayout(path: Path) -> None:
    # Same words as quarterly-report.pdf, different font size, margins and line breaks.
    # The API hashes whitespace-collapsed text, so this should be a cache hit.
    title, *body = QUARTERLY
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=4 * cm, rightMargin=4 * cm)
    style = STYLES["BodyText"].clone("big", fontSize=14, leading=20)
    doc.build([para(title, "Heading1"), *[Paragraph(p, style) for p in body]])


def product_spec(path: Path) -> None:
    s = SPEC
    build(
        path,
        [
            para(s["title"], "Title"),
            para(s["intro"]),
            para("Goals", "Heading2"),
            ListFlowable([ListItem(para(g)) for g in s["goals"]], bulletType="bullet"),
            para("Non-goals", "Heading2"),
            para(s["non_goals"]),
            para("Timeline", "Heading2"),
            Table(s["table"]),
        ],
    )


def research_abstract(path: Path) -> None:
    build(path, [para("Abstract", "Heading1"), para(ABSTRACT)])


def multipage_handbook(path: Path) -> None:
    rng = random.Random(42)
    story = [para("Engineering Handbook", "Title")]
    for chapter in range(1, 16):
        topic = TOPICS[chapter % len(TOPICS)]
        story.append(para(f"Chapter {chapter}: {topic.title()}", "Heading1"))
        for _ in range(6):
            a, b = rng.sample(TOPICS, 2)
            story.append(
                para(
                    f"Good {topic} starts with clear ownership. Teams that pair {a} with {b} "
                    f"recover faster from failures and ship with fewer regressions. Measure before "
                    f"optimising, and write down the decision so the next person knows why."
                )
            )
        story.append(PageBreak())
    build(path, story)


def unicode_text(path: Path) -> None:
    # Built-in fonts cover Latin-1, so stick to accented Latin text.
    build(
        path,
        [
            para("Café menu / Menú del café", "Title"),
            para("Crème brûlée, jalapeño crêpes and piña colada are served daily until 22:00."),
            para("Señor García's café in Zürich offers smørrebrød on Fridays. Prices include VAT."),
        ],
    )


# --- documents the API should reject ---------------------------------------


def image_only(path: Path) -> None:
    # A "scanned" page: the text is pixels, so there is nothing to extract (422).
    img = Image.new("RGB", (1200, 400), "white")
    ImageDraw.Draw(img).text((40, 180), "This text is an image, not real PDF text.", fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    c = canvas.Canvas(str(path), pagesize=A4)
    c.drawImage(ImageReader(io.BytesIO(buf.getvalue())), 2 * cm, 20 * cm, width=17 * cm, height=6 * cm)
    c.save()


def blank_page(path: Path) -> None:
    c = canvas.Canvas(str(path), pagesize=A4)
    c.showPage()
    c.save()


def encrypted(path: Path) -> None:
    buf = io.BytesIO()
    SimpleDocTemplate(buf, pagesize=A4).build([para("Top secret quarterly numbers.")])
    writer = PdfWriter()
    for page in PdfReader(io.BytesIO(buf.getvalue())).pages:
        writer.add_page(page)
    writer.encrypt(user_password="secret", owner_password="owner")  # RC4: no extra deps
    with path.open("wb") as fh:
        writer.write(fh)


def corrupt(path: Path) -> None:
    # Right magic bytes, garbage after them.
    path.write_bytes(b"%PDF-1.7\n" + os.urandom(2048))


def not_really_a_pdf(path: Path) -> None:
    # A text file with a .pdf extension: the magic-byte check should catch it (415).
    path.write_text("Just plain text pretending to be a PDF.\n")


def too_large(path: Path) -> None:
    # Random noise doesn't compress, so this lands well over the 5 MB default limit (413).
    img = Image.frombytes("RGB", (1600, 1600), os.urandom(1600 * 1600 * 3))
    c = canvas.Canvas(str(path), pagesize=A4)
    c.drawString(2 * cm, 28 * cm, "Oversized upload test")
    c.drawImage(ImageReader(img), 1 * cm, 1 * cm, width=19 * cm, height=19 * cm)
    c.save()


GENERATORS = {
    "valid/quarterly-report.pdf": quarterly_report,
    "valid/quarterly-report-relayout.pdf": quarterly_report_relayout,
    "valid/product-spec.pdf": product_spec,
    "valid/research-abstract.pdf": research_abstract,
    "valid/multipage-handbook.pdf": multipage_handbook,
    "valid/unicode-text.pdf": unicode_text,
    "invalid/image-only.pdf": image_only,
    "invalid/blank-page.pdf": blank_page,
    "invalid/encrypted.pdf": encrypted,
    "invalid/corrupt.pdf": corrupt,
    "invalid/not-a-pdf.pdf": not_really_a_pdf,
    "invalid/too-large.pdf": too_large,
}


def main() -> None:
    for name, make in GENERATORS.items():
        path = OUT / name
        path.parent.mkdir(parents=True, exist_ok=True)
        make(path)
        print(f"{path.stat().st_size:>10,}  {path.relative_to(OUT.parents[2])}")


if __name__ == "__main__":
    main()
