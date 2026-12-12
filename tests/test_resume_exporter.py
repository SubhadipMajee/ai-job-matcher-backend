"""
Unit tests for Phase 1: ATS-friendly PDF & DOCX resume export engine.
"""

import io
import zipfile

import pdfplumber
import pytest
from docx import Document

from src.resume_exporter import (
    build_export_filename,
    export_resume_docx,
    export_resume_pdf,
    parse_inline_spans,
    parse_resume_markdown,
)


SAMPLE_RESUME = """## Alex Rivera
alex.rivera@example.com | +1 (555) 123-4567 | San Francisco, CA | github.com/arivera

### Summary
Senior Backend Engineer with 6+ years building **Python** and **FastAPI** microservices.

### Experience
**Senior Software Engineer | Acme Corp** *2022 – Present*
- Architected high-throughput REST APIs serving 10M+ requests/day with **99.95% uptime**.
- Reduced database query latency by 42% using PostgreSQL indexing and Redis caching.

**Software Engineer | Beta Labs** *2019 – 2022*
* Built automated CI/CD pipelines in GitHub Actions and Docker.

### Skills
Python, FastAPI, PostgreSQL, Docker, AWS, Kubernetes
"""


def test_parse_inline_spans_bold_and_italic():
    spans = parse_inline_spans("**Senior Engineer | Acme** *2022 - Present* and ***Lead***")
    assert [(s.text, s.bold, s.italic) for s in spans] == [
        ("Senior Engineer | Acme", True, False),
        (" ", False, False),
        ("2022 - Present", False, True),
        (" and ", False, False),
        ("Lead", True, True),
    ]


def test_parse_resume_markdown_structure():
    blocks = parse_resume_markdown(SAMPLE_RESUME)
    kinds = [b.kind for b in blocks]
    assert kinds[0] == "name"
    assert kinds[1] == "contact"
    assert "section" in kinds
    assert "bullet" in kinds
    assert "paragraph" in kinds
    assert blocks[0].text == "Alex Rivera"
    assert "alex.rivera@example.com" in blocks[1].text


@pytest.mark.parametrize("bad_input", ["", "   \n\t  ", "---\n```"])
def test_parse_resume_markdown_rejects_empty(bad_input):
    with pytest.raises(ValueError):
        parse_resume_markdown(bad_input)


def test_build_export_filename_sanitizes_and_defaults():
    assert build_export_filename("Acme Corp.", "Senior SWE (Remote)", "pdf") == "Acme_Corp_Senior_SWE_Remote_Resume.pdf"
    assert build_export_filename("", "", "docx") == "Tailored_Resume.docx"
    with pytest.raises(ValueError):
        build_export_filename("Acme", "SWE", "exe")


def test_export_resume_pdf_produces_readable_ats_pdf():
    pdf_bytes = export_resume_pdf(SAMPLE_RESUME)
    assert pdf_bytes.startswith(b"%PDF-")
    assert len(pdf_bytes) > 1000

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        extracted = "\n".join(page.extract_text() or "" for page in pdf.pages)

    assert "Alex Rivera" in extracted
    assert "SUMMARY" in extracted
    assert "EXPERIENCE" in extracted
    assert "Acme Corp" in extracted
    assert "PostgreSQL" in extracted


def test_export_resume_pdf_handles_unicode_and_multipage():
    long_bullets = "\n".join(
        f"- Delivered feature #{i} with **low latency** — improved UX by {i}% • verified in prod."
        for i in range(1, 65)
    )
    resume = f"## Jordan Lee ✦\njordan@example.com | Remote\n\n### Experience\n{long_bullets}\n"
    pdf_bytes = export_resume_pdf(resume)

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        assert len(pdf.pages) >= 2
        full_text = "\n".join(page.extract_text() or "" for page in pdf.pages)

    assert "Jordan Lee" in full_text
    assert "Delivered feature #64" in full_text


def test_export_resume_docx_produces_valid_word_document():
    docx_bytes = export_resume_docx(SAMPLE_RESUME)
    assert len(docx_bytes) > 2000

    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as zf:
        assert "word/document.xml" in zf.namelist()

    doc = Document(io.BytesIO(docx_bytes))
    paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
    joined = "\n".join(paragraphs)

    assert "Alex Rivera" in joined
    assert "SUMMARY" in joined
    assert "EXPERIENCE" in joined
    assert "Acme Corp" in joined
    assert "99.95% uptime" in joined
    assert any(p.style.name == "List Bullet" for p in doc.paragraphs)


def test_export_resume_pdf_aligns_contact_and_preserves_unicode_hyphens_and_spaces():
    resume = (
        "## Subhadip Majee\n"
        "+91 93397 89221 | sovomajee@gmail.com | Kolkata | LinkedIn | GitHub\n\n"
        "### Summary\n"
        "Final\u2011year student with hands\u2010on Python\u202f&\u202fFastAPI experience.\n\n"
        "### Education\n"
        "**B.Tech CSE | Techno India University**\n"
        "*June\u202f2023 \u2013 August\u20092027* - CGPA: 7.22/10\n"
    )
    pdf_bytes = export_resume_pdf(resume)

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        assert len(pdf.pages) == 1
        page = pdf.pages[0]
        words = page.extract_words()
        extracted = page.extract_text() or ""

    name_word = next(w for w in words if w["text"] == "Subhadip")
    contact_word = next(w for w in words if w["text"] == "+91")
    assert abs(contact_word["x0"] - name_word["x0"]) < 2.0
    assert contact_word["x0"] < page.width / 4

    assert "Final-year" in extracted
    assert "hands-on" in extracted
    assert "Python & FastAPI" in extracted
    assert "June 2023 - August 2027" in extracted
