"""
ATS-friendly resume export engine.

Parses structured Markdown resumes (matching RESUME_FORMAT_INSTRUCTIONS) and
renders clean, single-column PDF and DOCX documents ready for job applications.
"""

from __future__ import annotations

import io
import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from fpdf import FPDF


BlockKind = Literal["name", "contact", "section", "bullet", "paragraph"]

_BULLET_RE = re.compile(r"^\s*(?:[-•*▪◦])\s+(.+)$")
_RULE_RE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")
_INLINE_SPAN_RE = re.compile(r"(\*\*\*[^*]+\*\*\*|\*\*[^*]+\*\*|\*[^*]+\*)")
_FILENAME_UNSAFE_RE = re.compile(r"[^A-Za-z0-9]+")

_UNICODE_REPLACEMENTS = {
    "\u00a0": " ",     # non-breaking space
    "\u00ad": "-",     # soft hyphen
    "\u2010": "-",     # unicode hyphen
    "\u2011": "-",     # non-breaking hyphen
    "\u2012": "-",     # figure dash
    "\u2013": "-",     # en-dash
    "\u2014": "--",    # em-dash
    "\u2015": "--",    # horizontal bar
    "\u2212": "-",     # minus sign
    "\ufe58": "-",     # small em-dash
    "\ufe63": "-",     # small hyphen-minus
    "\uff0d": "-",     # fullwidth hyphen-minus
    "\u2018": "'",     # left single quote
    "\u2019": "'",     # right single quote
    "\u201a": ",",     # single low-9 quote
    "\u201c": '"',     # left double quote
    "\u201d": '"',     # right double quote
    "\u201e": '"',     # double low-9 quote
    "\u2022": "-",     # bullet
    "\u2026": "...",   # ellipsis
    "\u202f": " ",     # narrow no-break space
    "\u2009": " ",     # thin space
    "\u200b": "",      # zero-width space
    "\u200c": "",      # zero-width non-joiner
    "\u200d": "",      # zero-width joiner
    "\ufeff": "",      # BOM
    "\u2192": "->",    # right arrow
    "\u21d2": "=>",    # double right arrow
}


@dataclass(frozen=True)
class ResumeBlock:
    """Logical structural block extracted from a Markdown resume."""

    kind: BlockKind
    text: str


@dataclass(frozen=True)
class TextSpan:
    """Inline formatted text run."""

    text: str
    bold: bool = False
    italic: bool = False


def normalize_resume_text(text: str) -> str:
    """
    Normalize Unicode whitespace, hyphens/dashes, and typographic punctuation
    so characters like non-breaking hyphens or narrow spaces are never lost.
    """
    nfkc = unicodedata.normalize("NFKC", text)
    out: list[str] = []
    for ch in nfkc:
        if ch in _UNICODE_REPLACEMENTS:
            out.append(_UNICODE_REPLACEMENTS[ch])
            continue
        cat = unicodedata.category(ch)
        if cat == "Zs":
            out.append(" ")
        elif cat == "Pd":
            out.append("-")
        elif cat == "Cf":
            continue
        else:
            out.append(ch)
    return "".join(out)


def parse_inline_spans(text: str) -> list[TextSpan]:
    """Split a line into plain, bold, and italic TextSpan segments."""
    if not text:
        return []

    spans: list[TextSpan] = []
    pos = 0
    for match in _INLINE_SPAN_RE.finditer(text):
        if match.start() > pos:
            spans.append(TextSpan(text[pos:match.start()]))

        token = match.group(0)
        if token.startswith("***") and token.endswith("***"):
            spans.append(TextSpan(token[3:-3], bold=True, italic=True))
        elif token.startswith("**") and token.endswith("**"):
            spans.append(TextSpan(token[2:-2], bold=True, italic=False))
        else:
            spans.append(TextSpan(token[1:-1], bold=False, italic=True))
        pos = match.end()

    if pos < len(text):
        spans.append(TextSpan(text[pos:]))

    return spans


def parse_resume_markdown(resume_text: str) -> list[ResumeBlock]:
    """
    Parse a Markdown or plain-text resume into ordered ResumeBlock items.

    Raises:
        ValueError: If resume_text is empty or contains only whitespace.
    """
    if not resume_text or not resume_text.strip():
        raise ValueError("Resume text cannot be empty.")

    cleaned_text = normalize_resume_text(resume_text)
    blocks: list[ResumeBlock] = []
    expect_contact = False
    seen_name = False

    for raw_line in cleaned_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        # Ignore accidental code fences or horizontal rules from LLM output
        if line.startswith("```") or _RULE_RE.match(line):
            continue

        if line.startswith("## "):
            name_text = line[3:].strip()
            if name_text:
                blocks.append(ResumeBlock("name", name_text))
                seen_name = True
                expect_contact = True
            continue

        if line.startswith("# ") and not seen_name:
            name_text = line[2:].strip()
            if name_text:
                blocks.append(ResumeBlock("name", name_text))
                seen_name = True
                expect_contact = True
            continue

        if line.startswith("### "):
            expect_contact = False
            section_text = line[4:].strip()
            if section_text:
                blocks.append(ResumeBlock("section", section_text))
            continue

        bullet_match = _BULLET_RE.match(raw_line)
        if bullet_match:
            expect_contact = False
            blocks.append(ResumeBlock("bullet", bullet_match.group(1).strip()))
            continue

        if expect_contact:
            expect_contact = False
            blocks.append(ResumeBlock("contact", line))
            continue

        blocks.append(ResumeBlock("paragraph", line))

    if not blocks:
        raise ValueError("Resume text contains no exportable content.")

    return blocks


def build_export_filename(
    company: str = "",
    job_title: str = "",
    ext: str = "pdf",
) -> str:
    """Build a safe, clean attachment filename for an exported resume."""
    clean_ext = ext.lower().lstrip(".")
    if clean_ext not in {"pdf", "docx"}:
        raise ValueError(f"Unsupported export format: {ext}")

    parts: list[str] = []
    for raw in (company, job_title):
        cleaned = _FILENAME_UNSAFE_RE.sub("_", (raw or "").strip()).strip("_")
        if cleaned:
            parts.append(cleaned[:40])

    stem = "_".join(parts) + "_Resume" if parts else "Tailored_Resume"
    return f"{stem}.{clean_ext}"


# ── PDF Rendering ────────────────────────────────────────────────────────────

def _to_pdf_safe(text: str) -> str:
    """Normalize text and encode safely for PDF core Helvetica (Latin-1)."""
    normalized = normalize_resume_text(text)
    return normalized.encode("latin-1", errors="ignore").decode("latin-1")


def _write_pdf_spans(
    pdf: FPDF,
    text: str,
    line_height: float,
    font_size: float,
    color: tuple[int, int, int],
) -> None:
    """Write inline bold/italic spans at the current cursor position."""
    pdf.set_text_color(*color)
    spans = parse_inline_spans(text)
    if not spans:
        return

    for span in spans:
        style = ""
        if span.bold:
            style += "B"
        if span.italic:
            style += "I"
        pdf.set_font("Helvetica", style=style, size=font_size)
        safe_text = _to_pdf_safe(span.text)
        if safe_text:
            pdf.write(line_height, safe_text)


def _starts_bold(text: str) -> bool:
    """Return True if a paragraph starts with bold text (e.g. role/project title)."""
    spans = parse_inline_spans(text)
    return bool(spans and spans[0].bold)


def export_resume_pdf(resume_text: str) -> bytes:
    """
    Render a Markdown resume as a single-column, ATS-friendly PDF document.

    Returns:
        Raw PDF file bytes.
    """
    blocks = parse_resume_markdown(resume_text)

    pdf = FPDF(orientation="P", unit="mm", format="Letter")
    margin_x = 12.5
    margin_y = 11.0
    pdf.set_margins(margin_x, margin_y, margin_x)
    pdf.set_auto_page_break(auto=True, margin=margin_y)
    pdf.add_page()

    name_block = next((b for b in blocks if b.kind == "name"), None)
    if name_block:
        pdf.set_title(_to_pdf_safe(f"{name_block.text} - Resume"))
    pdf.set_creator("AI Job Matcher")

    content_width = pdf.w - (2 * margin_x)
    line_h = 4.0
    has_header_rule = False

    for idx, block in enumerate(blocks):
        prev_kind = blocks[idx - 1].kind if idx > 0 else None

        if block.kind == "name":
            pdf.set_x(margin_x)
            pdf.set_font("Helvetica", style="B", size=16.5)
            pdf.set_text_color(15, 23, 42)
            pdf.multi_cell(
                content_width,
                6.4,
                _to_pdf_safe(block.text),
                new_x="LMARGIN",
                new_y="NEXT",
            )
            next_is_contact = idx + 1 < len(blocks) and blocks[idx + 1].kind == "contact"
            if not next_is_contact:
                pdf.ln(1.2)
                y = pdf.get_y()
                pdf.set_draw_color(203, 213, 225)
                pdf.line(margin_x, y, pdf.w - margin_x, y)
                pdf.ln(2.2)
                has_header_rule = True

        elif block.kind == "contact":
            pdf.set_x(margin_x)
            pdf.set_font("Helvetica", style="", size=9.0)
            pdf.set_text_color(71, 85, 105)
            pdf.multi_cell(
                content_width,
                4.0,
                _to_pdf_safe(block.text),
                new_x="LMARGIN",
                new_y="NEXT",
            )
            pdf.ln(1.4)
            y = pdf.get_y()
            pdf.set_draw_color(203, 213, 225)
            pdf.line(margin_x, y, pdf.w - margin_x, y)
            pdf.ln(2.0)
            has_header_rule = True

        elif block.kind == "section":
            # Prevent orphaned section headers near the bottom of a page
            if pdf.get_y() > pdf.page_break_trigger - 16:
                pdf.add_page()
            elif idx > 0 and not (idx <= 2 and has_header_rule and prev_kind in {"name", "contact"}):
                pdf.ln(2.0)

            pdf.set_x(margin_x)
            pdf.set_font("Helvetica", style="B", size=10.0)
            pdf.set_text_color(30, 58, 95)
            pdf.multi_cell(
                content_width,
                4.6,
                _to_pdf_safe(block.text.upper()),
                new_x="LMARGIN",
                new_y="NEXT",
            )
            y = pdf.get_y() + 0.4
            pdf.set_draw_color(203, 213, 225)
            pdf.line(margin_x, y, pdf.w - margin_x, y)
            pdf.ln(1.6)

        elif block.kind == "bullet":
            bullet_indent = 4.2
            bullet_y = pdf.get_y()
            pdf.set_fill_color(51, 65, 85)
            pdf.circle(margin_x + 1.8, bullet_y + (line_h / 2) - 0.1, 0.45, style="F")

            pdf.set_left_margin(margin_x + bullet_indent)
            pdf.set_x(margin_x + bullet_indent)
            _write_pdf_spans(pdf, block.text, line_height=line_h, font_size=9.5, color=(31, 41, 55))
            pdf.ln(line_h + 0.5)
            pdf.set_left_margin(margin_x)
            pdf.set_x(margin_x)

        else:  # paragraph
            if prev_kind == "bullet" and _starts_bold(block.text):
                pdf.ln(1.2)
            pdf.set_x(margin_x)
            _write_pdf_spans(pdf, block.text, line_height=line_h, font_size=9.5, color=(31, 41, 55))
            pdf.ln(line_h + 0.6)

    return bytes(pdf.output())


# ── DOCX Rendering ───────────────────────────────────────────────────────────

def _add_bottom_border(paragraph, color_hex: str = "CBD5E1", size: str = "4") -> None:
    """Attach a subtle bottom border to a python-docx paragraph."""
    p_pr = paragraph._p.get_or_add_pPr()
    p_bdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), size)
    bottom.set(qn("w:space"), "3")
    bottom.set(qn("w:color"), color_hex)
    p_bdr.append(bottom)
    p_pr.append(p_bdr)


def _append_inline_runs(paragraph, text: str, font_size_pt: float, color: RGBColor) -> None:
    """Populate a python-docx paragraph with bold/italic runs from inline spans."""
    for span in parse_inline_spans(text):
        run = paragraph.add_run(span.text)
        run.bold = span.bold
        run.italic = span.italic
        run.font.name = "Calibri"
        run.font.size = Pt(font_size_pt)
        run.font.color.rgb = color


def export_resume_docx(resume_text: str) -> bytes:
    """
    Render a Markdown resume as a clean, ATS-friendly Word (.docx) document.

    Returns:
        Raw DOCX file bytes.
    """
    blocks = parse_resume_markdown(resume_text)
    doc = Document()

    for section in doc.sections:
        section.top_margin = Inches(0.5)
        section.bottom_margin = Inches(0.5)
        section.left_margin = Inches(0.6)
        section.right_margin = Inches(0.6)

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(10)
    normal_style.font.color.rgb = RGBColor(31, 41, 55)

    body_color = RGBColor(31, 41, 55)

    for idx, block in enumerate(blocks):
        prev_kind = blocks[idx - 1].kind if idx > 0 else None

        if block.kind == "name":
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(0)
            next_is_contact = idx + 1 < len(blocks) and blocks[idx + 1].kind == "contact"
            p.paragraph_format.space_after = Pt(2 if next_is_contact else 6)
            run = p.add_run(block.text)
            run.bold = True
            run.font.name = "Calibri"
            run.font.size = Pt(17)
            run.font.color.rgb = RGBColor(15, 23, 42)
            if not next_is_contact:
                _add_bottom_border(p)

        elif block.kind == "contact":
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(6)
            run = p.add_run(block.text)
            run.font.name = "Calibri"
            run.font.size = Pt(9.5)
            run.font.color.rgb = RGBColor(71, 85, 105)
            _add_bottom_border(p)

        elif block.kind == "section":
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(8)
            p.paragraph_format.space_after = Pt(3)
            p.paragraph_format.keep_with_next = True
            run = p.add_run(block.text.upper())
            run.bold = True
            run.font.name = "Calibri"
            run.font.size = Pt(10.5)
            run.font.color.rgb = RGBColor(30, 58, 95)
            _add_bottom_border(p)

        elif block.kind == "bullet":
            p = doc.add_paragraph(style="List Bullet")
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(1.5)
            p.paragraph_format.line_spacing = 1.12
            _append_inline_runs(p, block.text, font_size_pt=10, color=body_color)

        else:  # paragraph
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(5 if (prev_kind == "bullet" and _starts_bold(block.text)) else 2)
            p.paragraph_format.space_after = Pt(1.5)
            p.paragraph_format.line_spacing = 1.12
            _append_inline_runs(p, block.text, font_size_pt=10, color=body_color)

    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()
