"""
Datesheet Document Parsing & Printable School-Branded HTML Generator (Phase 6).
Supports text-based PDFs, scanned PDFs, PNG, JPG/JPEG, and CSV/TXT.
"""
from __future__ import annotations
import io
import re
import csv
import json
import html
import logging
import threading
from datetime import datetime, date
from typing import Optional, List, Dict, Any, Tuple
from sqlalchemy.orm import Session

try:
    import pypdf
except ImportError:
    pypdf = None

try:
    from PIL import Image
except ImportError:
    Image = None

try:
    import pytesseract
except ImportError:
    pytesseract = None

from models.subject import Subject
from services.timetable_parser import SUBJECT_ALIAS_MAP
from services.gemini_service import get_genai_client

logger = logging.getLogger("services.datesheet_parser")

ALLOWED_EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".csv", ".txt"}

_DATE_PATTERNS = [
    # 2026-03-15
    (re.compile(r"\b(\d{4}-\d{2}-\d{2})\b"), ["%Y-%m-%d"]),
    # 15/03/2026 or 15-03-2026
    (re.compile(r"\b(\d{1,2}[/-]\d{1,2}[/-]\d{4})\b"), ["%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y", "%m-%d-%Y"]),
    # 15 Mar 2026 or 15 March 2026
    (re.compile(r"\b(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\s+\d{4})\b", re.I), ["%d %b %Y", "%d %B %Y"]),
    # Mar 15, 2026
    (re.compile(r"\b((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4})\b", re.I), ["%b %d, %Y", "%b %d %Y", "%B %d, %Y", "%B %d %Y"]),
]

_TIME_RANGE_RE = re.compile(
    r"(\d{1,2}:\d{2}\s*(?:AM|PM)?)\s*(?:-|to|–|—)\s*(\d{1,2}:\d{2}\s*(?:AM|PM)?)",
    re.I,
)
_CLASS_RE = re.compile(r"(?:class|grade|std)\s*[:\-]?\s*([0-9]{1,2}|LKG|UKG|KG|Nursery)(?:\s*[-\s]\s*([A-Z]))?", re.I)


def _normalize_date(text: str) -> Optional[date]:
    for rx, fmts in _DATE_PATTERNS:
        m = rx.search(text)
        if not m:
            continue
        raw = re.sub(r"\bSept\b", "Sep", m.group(1), flags=re.I)
        for fmt in fmts:
            try:
                return datetime.strptime(raw.strip(), fmt).date()
            except ValueError:
                continue
    return None


def _to_24h(t_str: str) -> str:
    s = t_str.strip().upper()
    for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M"):
        try:
            return datetime.strptime(s, fmt).strftime("%H:%M")
        except ValueError:
            continue
    return t_str.strip()


def _normalize_str(val: str) -> str:
    return re.sub(r"\s+", " ", (val or "").strip()).lower()


def _match_subject(
    raw_name: str,
    raw_code: Optional[str],
    subjects: List[Subject],
) -> Optional[Subject]:
    norm_name = _normalize_str(raw_name)
    norm_code = _normalize_str(raw_code or "")

    # 1. Exact code match
    if norm_code:
        for s in subjects:
            if s.code and _normalize_str(s.code) == norm_code:
                return s

    # 2. Exact name match
    for s in subjects:
        if _normalize_str(s.name) == norm_name:
            return s

    # 3. Alias lookup
    alias_candidates = []
    if norm_code and norm_code in SUBJECT_ALIAS_MAP:
        alias_candidates.extend(SUBJECT_ALIAS_MAP[norm_code])
    if norm_name in SUBJECT_ALIAS_MAP:
        alias_candidates.extend(SUBJECT_ALIAS_MAP[norm_name])
    for cand in alias_candidates:
        c_norm = _normalize_str(cand)
        for s in subjects:
            if _normalize_str(s.name) == c_norm:
                return s

    # 4. Substring containment fallback (longest match)
    if len(norm_name) >= 3:
        matches = [s for s in subjects if norm_name in _normalize_str(s.name) or _normalize_str(s.name) in norm_name]
        if len(matches) == 1:
            return matches[0]

    return None


def _extract_raw_text(file_bytes: bytes, ext: str) -> Tuple[str, str]:
    """Extract text from PDF, image, or text/csv. Returns (text, method)."""
    if ext in {".csv", ".txt"}:
        for enc in ("utf-8", "latin-1"):
            try:
                return file_bytes.decode(enc), f"{ext.lstrip('.')}_text"
            except UnicodeDecodeError:
                continue
        return "", f"{ext.lstrip('.')}_failed"

    if ext == ".pdf":
        text_parts = []
        if pypdf is not None:
            try:
                reader = pypdf.PdfReader(io.BytesIO(file_bytes))
                for page in reader.pages:
                    txt = page.extract_text() or ""
                    if txt.strip():
                        text_parts.append(txt)
            except Exception as e:
                logger.warning("pypdf extraction failed: %s", e)
        joined = "\n".join(text_parts).strip()
        if joined:
            return joined, "pypdf_text"

        # Fallback: Gemini vision if available (bounded timeout)
        ai_text = _gemini_extract_datesheet_text(file_bytes, "application/pdf")
        if ai_text:
            return ai_text, "gemini_pdf_ocr"
        return "", "pdf_empty"

    if ext in {".png", ".jpg", ".jpeg"}:
        if pytesseract is not None and Image is not None:
            try:
                img = Image.open(io.BytesIO(file_bytes))
                txt = (pytesseract.image_to_string(img) or "").strip()
                if txt:
                    return txt, "tesseract_ocr"
            except Exception as e:
                logger.warning("pytesseract failed: %s", e)
        mime = "image/png" if ext == ".png" else "image/jpeg"
        ai_text = _gemini_extract_datesheet_text(file_bytes, mime)
        if ai_text:
            return ai_text, "gemini_vision_ocr"
        return "", "image_empty"

    return "", "unsupported"


def _gemini_extract_datesheet_text(file_bytes: bytes, mime_type: str) -> str:
    """Optional AI OCR fallback with strict 10s timeout so offline envs never hang."""
    client = get_genai_client()
    if not client:
        return ""
    result_box: Dict[str, str] = {"text": ""}

    def _run():
        try:
            prompt = (
                "Extract all exam datesheet rows from this document. "
                "Output one line per exam paper in the format: "
                "YYYY-MM-DD | HH:MM-HH:MM | Grade-Section | Subject Name | Subject Code"
            )
            resp = client.models.generate_content(
                model="gemini-2.5-flash",
                contents=[
                    {"inline_data": {"mime_type": mime_type, "data": __import__("base64").b64encode(file_bytes).decode("ascii")}},
                    prompt,
                ],
            )
            result_box["text"] = getattr(resp, "text", "") or ""
        except Exception as e:
            logger.debug("Gemini datesheet OCR skipped/failed: %s", e)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(timeout=10.0)
    return result_box["text"].strip()


def _parse_lines_to_rows(
    raw_text: str,
    ext: str,
    subjects: List[Subject],
    default_grades: List[str],
    default_sections: List[str],
) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not raw_text.strip():
        return rows

    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    if ext == ".csv":
        reader = csv.reader(io.StringIO(raw_text))
        parsed_csv = []
        for row_vals in reader:
            if not any(v.strip() for v in row_vals):
                continue
            parsed_csv.append(" | ".join(v.strip() for v in row_vals if v.strip()))
        if parsed_csv:
            lines = parsed_csv

    for idx, line in enumerate(lines, start=1):
        # Skip obvious header lines
        low = line.lower()
        if idx == 1 and ("subject" in low and ("date" in low or "time" in low)):
            continue

        exam_dt = _normalize_date(line)
        if not exam_dt:
            continue

        tm = _TIME_RANGE_RE.search(line)
        start_time = _to_24h(tm.group(1)) if tm else "09:00"
        end_time = _to_24h(tm.group(2)) if tm else "12:00"

        cm = _CLASS_RE.search(line)
        grade = cm.group(1).upper() if cm else (default_grades[0] if default_grades else "10")
        section = cm.group(2).upper() if (cm and cm.group(2)) else (default_sections[0] if default_sections else "A")

        # Strip date, time, class tokens to isolate subject text
        cleaned = line
        for rx, _ in _DATE_PATTERNS:
            cleaned = rx.sub(" ", cleaned)
        cleaned = _TIME_RANGE_RE.sub(" ", cleaned)
        cleaned = _CLASS_RE.sub(" ", cleaned)
        # Remove weekday names
        cleaned = re.sub(r"\b(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday|Mon|Tue|Wed|Thu|Fri|Sat|Sun)\b", " ", cleaned, flags=re.I)

        parts = [p.strip() for p in re.split(r"[|,\t;]+", cleaned) if p.strip()]
        subj_candidate = ""
        code_candidate = None
        for p in parts:
            if re.fullmatch(r"\d+(\.\d+)?", p):
                continue
            if not subj_candidate:
                subj_candidate = p
            elif not code_candidate and len(p) <= 12:
                code_candidate = p

        subj_candidate = re.sub(r"\s+", " ", subj_candidate).strip(" -:|")
        if not subj_candidate:
            continue

        matched = _match_subject(subj_candidate, code_candidate, subjects)
        rows.append({
            "row_index": len(rows) + 1,
            "exam_date": exam_dt.isoformat(),
            "start_time": start_time,
            "end_time": end_time,
            "grade": grade,
            "section": section,
            "detected_subject": subj_candidate,
            "detected_code": code_candidate,
            "matched_subject_id": str(matched.id) if matched else None,
            "matched_subject_name": matched.name if matched else None,
            "matched_subject_code": matched.code if matched else None,
            "needs_review": matched is None,
            "max_marks": 100.0,
            "passing_marks": 33.0,
        })

    return rows


def parse_datesheet_document(
    file_bytes: bytes,
    filename: str,
    db: Session,
    school_id: str,
    default_grades: Optional[List[str]] = None,
    default_sections: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Parse an uploaded datesheet document into structured paper schedule rows."""
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Unsupported file format '{ext}'. Allowed: PDF, PNG, JPG, JPEG, CSV, TXT.")

    raw_text, method = _extract_raw_text(file_bytes, ext)
    subjects = (
        db.query(Subject)
        .filter(Subject.school_id == school_id, Subject.is_active == True)
        .order_by(Subject.sort_order.asc(), Subject.name.asc())
        .all()
    )

    rows = _parse_lines_to_rows(
        raw_text=raw_text,
        ext=ext,
        subjects=subjects,
        default_grades=default_grades or ["10"],
        default_sections=default_sections or ["A"],
    )

    unmatched = sorted({r["detected_subject"] for r in rows if r["needs_review"]})
    warnings = []
    if not rows:
        warnings.append(
            "No structured exam rows could be detected automatically. Please verify the file or add subject papers manually."
        )
    if unmatched:
        warnings.append(
            f"{len(unmatched)} subject(s) could not be matched automatically to your curriculum: {', '.join(unmatched)}."
        )

    return {
        "filename": filename,
        "extraction_method": method,
        "detected_count": len(rows),
        "rows": rows,
        "unmatched_subjects": unmatched,
        "warnings": warnings,
        "raw_text_preview": raw_text[:1200],
    }


def render_printable_datesheet_html(school: Any, exam: Any, papers: List[Any]) -> str:
    """Generate a clean, school-branded printable HTML datesheet from ExamPaperDB rows."""
    school_name = html.escape(getattr(school, "name", None) or "School Examination Cell")
    school_addr = html.escape(getattr(school, "address", None) or "")
    school_board = html.escape(getattr(school, "board", None) or "")
    brand_color = html.escape(getattr(school, "brand_color", None) or "#635bff")
    exam_name = html.escape(getattr(exam, "name", None) or "Examination")
    term = html.escape(getattr(exam, "term", None) or "")
    ay = html.escape(getattr(exam, "academic_year", None) or "")
    instructions = html.escape(getattr(exam, "instructions", None) or "Students must report 15 minutes before the scheduled start time.")

    table_rows = []
    for p in sorted(papers, key=lambda x: (str(x.exam_date), str(x.start_time), str(x.grade), str(x.section))):
        dt_str = p.exam_date.strftime("%d %b %Y") if p.exam_date else "-"
        day_str = p.exam_date.strftime("%A") if p.exam_date else "-"
        time_str = f"{p.start_time or '09:00'} - {p.end_time or '12:00'}"
        cls_str = f"{p.grade}-{p.section}"
        subj_str = html.escape(p.subject_name or "")
        code_str = html.escape(p.subject_code or "-")
        room_str = html.escape(p.room or "-")
        table_rows.append(
            f"<tr>"
            f"<td>{dt_str}</td>"
            f"<td>{day_str}</td>"
            f"<td>{html.escape(time_str)}</td>"
            f"<td>{html.escape(cls_str)}</td>"
            f"<td><strong>{subj_str}</strong></td>"
            f"<td>{code_str}</td>"
            f"<td>{int(p.max_marks or 100)}</td>"
            f"<td>{room_str}</td>"
            f"</tr>"
        )

    rows_html = "\n".join(table_rows) if table_rows else '<tr><td colspan="8" style="text-align:center;color:#64748b;">No papers scheduled yet.</td></tr>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>{exam_name} — Official Datesheet</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; color: #0f172a; margin: 0; padding: 32px; background: #fff; }}
  .header {{ border-bottom: 3px solid {brand_color}; padding-bottom: 16px; margin-bottom: 20px; display: flex; justify-content: space-between; align-items: flex-end; }}
  .school-name {{ font-size: 22px; font-weight: 700; color: #0f172a; margin: 0; }}
  .school-meta {{ font-size: 13px; color: #475569; margin-top: 4px; }}
  .badge {{ background: {brand_color}; color: #fff; padding: 6px 12px; border-radius: 6px; font-size: 12px; font-weight: 600; }}
  .exam-title {{ font-size: 18px; font-weight: 700; margin: 0 0 6px 0; color: {brand_color}; }}
  .exam-sub {{ font-size: 13px; color: #475569; margin-bottom: 18px; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 12px; font-size: 13px; }}
  th {{ background: #f8fafc; color: #334155; text-align: left; padding: 10px 12px; border: 1px solid #e2e8f0; font-weight: 600; }}
  td {{ padding: 9px 12px; border: 1px solid #e2e8f0; }}
  tr:nth-child(even) td {{ background: #fcfcfd; }}
  .notes {{ margin-top: 20px; padding: 12px 16px; background: #f8fafc; border-left: 3px solid {brand_color}; font-size: 12px; color: #334155; }}
  @media print {{ body {{ padding: 16px; }} }}
</style>
</head>
<body>
  <div class="header">
    <div>
      <h1 class="school-name">{school_name}</h1>
      <div class="school-meta">{school_addr} {(' | ' + school_board) if school_board else ''}</div>
    </div>
    <div class="badge">OFFICIAL DATESHEET</div>
  </div>
  <h2 class="exam-title">{exam_name}</h2>
  <div class="exam-sub">Academic Year: <strong>{ay}</strong> &nbsp;|&nbsp; Term: <strong>{term}</strong></div>
  <table>
    <thead>
      <tr>
        <th>Date</th>
        <th>Day</th>
        <th>Time</th>
        <th>Class</th>
        <th>Subject</th>
        <th>Code</th>
        <th>Max Marks</th>
        <th>Room</th>
      </tr>
    </thead>
    <tbody>
      {rows_html}
    </tbody>
  </table>
  <div class="notes">
    <strong>Instructions:</strong> {instructions}
  </div>
</body>
</html>"""
