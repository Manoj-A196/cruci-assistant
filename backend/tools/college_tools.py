"""College work suite: DOCX, PPTX, PDF generation, PDF reading, code runner, assignment tracker."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from docx import Document
from docx.shared import Inches, Pt, RGBColor
from pptx import Presentation
from pptx.dml.color import RGBColor as PptRGB
from pptx.util import Inches as PptInches, Pt as PptPt
from pypdf import PdfReader
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from backend.config import get_effective_runtime_config
from backend.database import (
    add_college_item,
    delete_college_item,
    list_college_items,
    update_college_item,
)


def _workspace_file(filename: str, subdir: str = "") -> Path:
    from backend.tools.workspace import resolve
    path = Path(filename)
    target = resolve(path if path.is_absolute() else Path(subdir) / path.name)
    if target.exists():
        raise ValueError("Choose a new filename to keep the existing file")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def create_word_document(
    filename: str,
    title: str,
    sections: list[dict[str, Any]],
    subtitle: str = "",
    author: str = "",
) -> dict[str, Any]:
    """
    Create a formatted Word (.docx) document for college assignments/reports.
    Each section dict supports: {"heading": str, "body": str, "bullets": list[str]}
    """
    if not filename.lower().endswith(".docx"):
        filename += ".docx"
    out_path = _workspace_file(filename, "Documents")

    doc = Document()
    if author:
        doc.core_properties.author = author

    title_p = doc.add_heading(title, level=0)
    if title_p.runs:
        title_p.runs[0].font.color.rgb = RGBColor(26, 54, 93)

    if subtitle:
        sub_p = doc.add_paragraph(subtitle)
        if sub_p.runs:
            sub_p.runs[0].italic = True
            sub_p.runs[0].font.size = Pt(11)
            sub_p.runs[0].font.color.rgb = RGBColor(90, 100, 120)

    for sec in sections:
        heading = sec.get("heading", "").strip()
        body = sec.get("body", "").strip()
        bullets = sec.get("bullets") or []
        if heading:
            h = doc.add_heading(heading, level=1)
            if h.runs:
                h.runs[0].font.color.rgb = RGBColor(30, 64, 175)
        if body:
            for para in body.split("\n\n"):
                if para.strip():
                    p = doc.add_paragraph(para.strip())
                    p.paragraph_format.space_after = Pt(6)
        for b in bullets:
            if str(b).strip():
                doc.add_paragraph(str(b).strip(), style="List Bullet")

    doc.save(str(out_path))
    return {"ok": True, "path": str(out_path), "filename": out_path.name}


def create_powerpoint(
    filename: str,
    title: str,
    slides: list[dict[str, Any]],
    subtitle: str = "Prepared with CRUCI",
) -> dict[str, Any]:
    """
    Create a clean widescreen PowerPoint (.pptx) presentation for seminars/college projects.
    Each slide dict supports: {"title": str, "bullets": list[str], "notes": str}
    """
    if not filename.lower().endswith(".pptx"):
        filename += ".pptx"
    out_path = _workspace_file(filename, "Presentations")

    prs = Presentation()
    prs.slide_width = PptInches(13.333)
    prs.slide_height = PptInches(7.5)

    # Dark modern theme on title slide
    title_slide = prs.slides.add_slide(prs.slide_layouts[0])
    bg = title_slide.background
    fill = bg.fill
    fill.solid()
    fill.fore_color.rgb = PptRGB(15, 23, 42)

    t_shape = title_slide.shapes.title
    t_shape.text = title
    for p in t_shape.text_frame.paragraphs:
        p.font.size = PptPt(40)
        p.font.bold = True
        p.font.color.rgb = PptRGB(248, 250, 252)

    if len(title_slide.placeholders) > 1:
        sub_shape = title_slide.placeholders[1]
        sub_shape.text = subtitle
        for p in sub_shape.text_frame.paragraphs:
            p.font.size = PptPt(20)
            p.font.color.rgb = PptRGB(148, 163, 184)

    for s in slides:
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        s_bg = slide.background
        s_fill = s_bg.fill
        s_fill.solid()
        s_fill.fore_color.rgb = PptRGB(248, 250, 252)

        st = slide.shapes.title
        st.text = s.get("title", "Slide")
        for p in st.text_frame.paragraphs:
            p.font.size = PptPt(28)
            p.font.bold = True
            p.font.color.rgb = PptRGB(15, 23, 42)

        body_tf = slide.placeholders[1].text_frame
        body_tf.clear()
        bullets = s.get("bullets") or []
        for idx, b in enumerate(bullets):
            p = body_tf.paragraphs[0] if idx == 0 else body_tf.add_paragraph()
            p.text = str(b).strip()
            p.level = 0
            p.font.size = PptPt(18)
            p.font.color.rgb = PptRGB(30, 41, 59)

        notes = s.get("notes", "")
        if notes:
            slide.notes_slide.notes_text_frame.text = notes

    prs.save(str(out_path))
    return {
        "ok": True,
        "path": str(out_path),
        "filename": out_path.name,
        "slide_count": len(slides) + 1,
    }


def create_pdf_document(
    filename: str,
    title: str,
    sections: list[dict[str, Any]],
    subtitle: str = "",
) -> dict[str, Any]:
    """
    Create a clean formatted PDF (.pdf) for study notes or lab submissions.
    Each section dict supports: {"heading": str, "body": str, "bullets": list[str]}
    """
    if not filename.lower().endswith(".pdf"):
        filename += ".pdf"
    out_path = _workspace_file(filename, "PDFs")

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "CRUCITitle",
        parent=styles["Title"],
        textColor=colors.HexColor("#1e3a8a"),
        fontSize=22,
        spaceAfter=8,
    )
    sub_style = ParagraphStyle(
        "CRUCISub",
        parent=styles["Normal"],
        textColor=colors.HexColor("#475569"),
        fontSize=11,
        spaceAfter=16,
    )
    h_style = ParagraphStyle(
        "CRUCIHeading",
        parent=styles["Heading2"],
        textColor=colors.HexColor("#1d4ed8"),
        fontSize=14,
        spaceBefore=10,
        spaceAfter=6,
    )
    body_style = ParagraphStyle(
        "CRUCIBody",
        parent=styles["Normal"],
        fontSize=10.5,
        leading=15,
        spaceAfter=6,
    )

    story = [Paragraph(_escape_xml(title), title_style)]
    if subtitle:
        story.append(Paragraph(_escape_xml(subtitle), sub_style))

    for sec in sections:
        heading = sec.get("heading", "").strip()
        body = sec.get("body", "").strip()
        bullets = sec.get("bullets") or []
        if heading:
            story.append(Paragraph(_escape_xml(heading), h_style))
        if body:
            for para in body.split("\n\n"):
                if para.strip():
                    story.append(Paragraph(_escape_xml(para.strip()).replace("\n", "<br/>"), body_style))
        for b in bullets:
            if str(b).strip():
                story.append(Paragraph(f"&bull; {_escape_xml(str(b).strip())}", body_style))
        story.append(Spacer(1, 4))

    doc = SimpleDocTemplate(str(out_path), pagesize=A4)
    doc.build(story)
    return {"ok": True, "path": str(out_path), "filename": out_path.name}


def _escape_xml(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def read_pdf_document(file_path: str, max_pages: int = 15) -> dict[str, Any]:
    """Extract text from a PDF file on disk."""
    from backend.tools.workspace import resolve
    p = resolve(file_path)
    if p.suffix.lower() != ".pdf":
        return {"ok": False, "error": "Choose a PDF"}
    if not p.exists():
        return {"ok": False, "error": f"PDF not found: {p}"}

    reader = PdfReader(str(p))
    total_pages = len(reader.pages)
    pages_text = []
    for idx in range(min(total_pages, max_pages)):
        txt = reader.pages[idx].extract_text() or ""
        pages_text.append(f"--- Page {idx + 1} ---\n{txt.strip()}")

    combined = "\n\n".join(pages_text)
    return {
        "ok": True,
        "path": str(p),
        "total_pages": total_pages,
        "pages_read": min(total_pages, max_pages),
        "text": combined[:24000],
    }


def run_python_code(
    code: str,
    filename: str = "lab_script.py",
    timeout_seconds: int = 20,
) -> dict[str, Any]:
    """Write and run Python code inside CollegeWorkspace/CodeRuns and return stdout/stderr."""
    if not filename.lower().endswith(".py"):
        filename += ".py"
    script_path = _workspace_file(filename, "CodeRuns")
    script_path.write_text(code, encoding="utf-8")

    try:
        proc = subprocess.run(
            [sys.executable, str(script_path)],
            cwd=str(script_path.parent),
            capture_output=True,
            text=True,
            timeout=max(1, min(timeout_seconds, 60)),
        )
        return {
            "ok": proc.returncode == 0,
            "path": str(script_path),
            "returncode": proc.returncode,
            "stdout": proc.stdout[:10000],
            "stderr": proc.stderr[:5000],
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "path": str(script_path), "error": f"Timed out after {timeout_seconds}s"}


def manage_college_tracker(
    action: str,
    course: str = "",
    title: str = "",
    due_date: str = "",
    status: str = "pending",
    notes: str = "",
    file_path: str = "",
    item_id: str = "",
) -> dict[str, Any]:
    """Track college assignments, labs, exams, and submissions."""
    act = action.lower().strip()
    if act == "list":
        items = list_college_items()
        return {"ok": True, "count": len(items), "items": items}
    if act == "add":
        if not title:
            return {"ok": False, "error": "title is required"}
        item = add_college_item(
            title=title,
            course=course,
            due_date=due_date,
            notes=notes,
            file_path=file_path,
        )
        return {"ok": True, "item": item}
    if act == "update":
        if not item_id:
            return {"ok": False, "error": "item_id is required"}
        updated = update_college_item(
            item_id=item_id,
            status=status or None,
            notes=notes or None,
            file_path=file_path or None,
        )
        if not updated:
            return {"ok": False, "error": f"Item {item_id} not found"}
        return {"ok": True, "item": updated}
    if act == "delete":
        if not item_id:
            return {"ok": False, "error": "item_id is required"}
        ok = delete_college_item(item_id)
        return {"ok": ok, "deleted": item_id}
    return {"ok": False, "error": f"Unsupported action: {action}"}
