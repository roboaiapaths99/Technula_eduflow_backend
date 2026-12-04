"""
Unified Examination, Subject Paper, Datesheet & Result Lifecycle API (Phase 6).
Hierarchy:
Academic Year -> Term -> Examination -> Applicable Classes & Sections ->
Subject Papers (ExamPaperDB) -> Student Marks (Mark) -> Approved Results -> Published Report Cards
"""
from __future__ import annotations
import json
import uuid
import logging
from pathlib import Path
from datetime import datetime, date, timezone, timedelta
from typing import Optional, List, Dict, Any
from pydantic import BaseModel
from fastapi import APIRouter, HTTPException, Depends, UploadFile, File, Query, BackgroundTasks
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session
from sqlalchemy import func

from db.session import get_db
from models.school import SchoolDB
from models.user_db import UserDB
from models.student_db import StudentDB
from models.parent_student_db import ParentStudentDB
from models.subject import Subject
from models.exam import Exam
from models.exam_paper_db import ExamPaperDB
from models.marks import Mark
from models.datesheet_db import DatesheetDB, DatesheetEntryDB
from models.teacher_assignment_db import TeacherAssignmentDB
from models.audit_log_db import AuditLogDB
from auth.dependencies import require_role, get_current_user
from services.datesheet_parser import parse_datesheet_document, render_printable_datesheet_html
from services.risk_engine import run_risk_evaluation
from services.exam_wizard_service import (
    resolve_curriculum_for_wizard,
    suggest_exam_dates,
    resolve_eligible_students_for_subject,
)
from services.marks_auth_service import check_paper_marks_authorization

logger = logging.getLogger("api.exam_api")
router = APIRouter(prefix="/exams", tags=["Examinations"])


# ─────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────
def _parse_date(val: Optional[str], field_name: str = "date") -> Optional[date]:
    if not val:
        return None
    try:
        return datetime.strptime(val.strip()[:10], "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid {field_name} format '{val}'. Expected YYYY-MM-DD.")


def _get_school_ay(db: Session, school_id: str) -> str:
    sch = db.query(SchoolDB).filter(SchoolDB.id == school_id).first()
    return (sch.academic_year if sch and sch.academic_year else "2025-26").strip()


def _audit(db: Session, school_id: str, user: Any, action: str, resource_type: str, resource_id: str, details: Dict[str, Any]):
    try:
        db.add(AuditLogDB(
            school_id=school_id,
            user_id=getattr(user, "id", None),
            user_email=getattr(user, "email", None),
            action=action,
            resource_type=resource_type,
            resource_id=str(resource_id),
            details=details,
        ))
        db.commit()
    except Exception:
        pass


def _calculate_grade(score: float, max_score: float, passing_marks: Optional[float] = None) -> str:
    if max_score <= 0:
        return "N/A"
    if passing_marks is not None and score < passing_marks:
        return "F"
    pct = (score / max_score) * 100.0
    if pct >= 90:
        return "A+"
    if pct >= 80:
        return "A"
    if pct >= 70:
        return "B+"
    if pct >= 60:
        return "B"
    if pct >= 50:
        return "C"
    if pct >= 40:
        return "D"
    return "F"


def _serialize_paper(p: ExamPaperDB) -> Dict[str, Any]:
    return {
        "id": str(p.id),
        "exam_id": str(p.exam_id),
        "grade": p.grade,
        "section": p.section,
        "subject_id": str(p.subject_id),
        "subject_name": p.subject_name,
        "subject_code": p.subject_code,
        "exam_date": p.exam_date.isoformat() if p.exam_date else None,
        "start_time": p.start_time,
        "end_time": p.end_time,
        "max_marks": p.max_marks,
        "passing_marks": p.passing_marks,
        "theory_max_marks": p.theory_max_marks,
        "practical_max_marks": p.practical_max_marks,
        "room": p.room,
        "instructions": p.instructions,
        "paper_status": p.paper_status,
        "return_reason": p.return_reason,
        "submitted_at": p.submitted_at.isoformat() if p.submitted_at else None,
        "approved_at": p.approved_at.isoformat() if p.approved_at else None,
    }


def _enrich_paper(db: Session, school_id: str, exam: Exam, p: ExamPaperDB) -> Dict[str, Any]:
    base = _serialize_paper(p)
    assigns = (
        db.query(TeacherAssignmentDB, UserDB)
        .join(UserDB, TeacherAssignmentDB.teacher_user_id == UserDB.id)
        .filter(
            TeacherAssignmentDB.school_id == school_id,
            TeacherAssignmentDB.academic_year == exam.academic_year,
            TeacherAssignmentDB.is_active == True,
            TeacherAssignmentDB.grade == p.grade,
            TeacherAssignmentDB.section == p.section,
            (TeacherAssignmentDB.subject_id == p.subject_id) | (TeacherAssignmentDB.subject_id == None),
        )
        .all()
    )
    teachers = []
    seen = set()
    for a, u in assigns:
        if str(u.id) in seen:
            continue
        seen.add(str(u.id))
        teachers.append({"id": str(u.id), "name": u.full_name or u.email, "role_type": a.role_type})
    base["assigned_teachers"] = teachers

    st_ids = [
        row[0]
        for row in db.query(StudentDB.id).filter(
            StudentDB.school_id == school_id,
            StudentDB.grade == p.grade,
            StudentDB.section == p.section,
            StudentDB.is_active == True,
        ).all()
    ]
    entered = absent = exempted = 0
    if st_ids:
        marks_rows = db.query(Mark).filter(
            Mark.school_id == school_id,
            Mark.exam_id == exam.id,
            Mark.subject_id == p.subject_id,
            Mark.student_id.in_(st_ids),
        ).all()
        for m in marks_rows:
            es = (getattr(m, "entry_status", None) or "ENTERED").upper()
            if es == "ENTERED":
                entered += 1
            elif es == "ABSENT":
                absent += 1
            elif es == "EXEMPTED":
                exempted += 1
    total_st = len(st_ids)
    base["marks_stats"] = {
        "total_students": total_st,
        "entered_count": entered,
        "absent_count": absent,
        "exempted_count": exempted,
        "pending_count": max(0, total_st - entered - absent - exempted),
    }
    return base


def _compute_exam_completeness(db: Session, school_id: str, exam: Exam) -> Dict[str, Any]:
    papers = db.query(ExamPaperDB).filter(ExamPaperDB.school_id == school_id, ExamPaperDB.exam_id == exam.id).all()
    if not papers:
        return {
            "paper_count": 0,
            "approved_papers": 0,
            "submitted_papers": 0,
            "returned_papers": 0,
            "total_expected_marks": 0,
            "entered_count": 0,
            "absent_count": 0,
            "exempted_count": 0,
            "pending_count": 0,
            "completion_pct": 0.0,
            "all_marks_complete": False,
            "all_papers_approved": False,
        }

    total_expected = 0
    entered = 0
    absent = 0
    exempted = 0
    approved_papers = 0
    submitted_papers = 0
    returned_papers = 0

    for p in papers:
        st = (p.paper_status or "DRAFT").upper()
        if st in {"APPROVED", "PUBLISHED"}:
            approved_papers += 1
        elif st == "SUBMITTED":
            submitted_papers += 1
        elif st == "RETURNED":
            returned_papers += 1

        st_ids = [
            row[0]
            for row in db.query(StudentDB.id).filter(
                StudentDB.school_id == school_id,
                StudentDB.grade == p.grade,
                StudentDB.section == p.section,
                StudentDB.is_active == True,
            ).all()
        ]
        total_expected += len(st_ids)
        if st_ids:
            marks_rows = db.query(Mark).filter(
                Mark.school_id == school_id,
                Mark.exam_id == exam.id,
                Mark.subject_id == p.subject_id,
                Mark.student_id.in_(st_ids),
            ).all()
            for m in marks_rows:
                es = (getattr(m, "entry_status", None) or "ENTERED").upper()
                if es == "ENTERED":
                    entered += 1
                elif es == "ABSENT":
                    absent += 1
                elif es == "EXEMPTED":
                    exempted += 1

    accounted = entered + absent + exempted
    pending = max(0, total_expected - accounted)
    pct = round((accounted / total_expected) * 100.0, 1) if total_expected > 0 else 0.0
    return {
        "paper_count": len(papers),
        "approved_papers": approved_papers,
        "submitted_papers": submitted_papers,
        "returned_papers": returned_papers,
        "total_expected_marks": total_expected,
        "entered_count": entered,
        "absent_count": absent,
        "exempted_count": exempted,
        "pending_count": pending,
        "completion_pct": pct,
        "all_marks_complete": total_expected > 0 and pending == 0,
        "all_papers_approved": len(papers) > 0 and approved_papers == len(papers),
    }


def _serialize_exam(db: Session, school_id: str, e: Exam, include_completeness: bool = True) -> Dict[str, Any]:
    data = {
        "id": str(e.id),
        "school_id": str(e.school_id),
        "name": e.name,
        "exam_code": e.exam_code,
        "term": e.term,
        "academic_year": e.academic_year,
        "exam_type": e.exam_type,
        "grade": e.grade,
        "applicable_levels": e.get_applicable_levels(),
        "applicable_grades": e.get_applicable_grades(),
        "applicable_sections": e.get_applicable_sections(),
        "date": e.date.isoformat() if e.date else None,
        "start_date": e.start_date.isoformat() if e.start_date else (e.date.isoformat() if e.date else None),
        "end_date": e.end_date.isoformat() if e.end_date else (e.date.isoformat() if e.date else None),
        "total_marks": e.total_marks,
        "passing_percentage": e.passing_percentage,
        "instructions": e.instructions,
        "lifecycle_status": e.lifecycle_status or ("RESULTS_PUBLISHED" if e.is_published else "DRAFT"),
        "schedule_published": bool(e.schedule_published),
        "is_published": bool(e.is_published),
        "needs_review": bool(e.needs_review),
        "created_at": e.created_at.isoformat() if e.created_at else None,
    }
    if include_completeness:
        data["stats"] = _compute_exam_completeness(db, school_id, e)
    return data


def _validate_paper_inputs(
    db: Session,
    school_id: str,
    exam: Exam,
    grade: str,
    section: str,
    subject_id: str,
    exam_date_val: date,
    start_time: str,
    end_time: str,
    max_marks: float,
    passing_marks: float,
    theory_max_marks: Optional[float],
    practical_max_marks: Optional[float],
    exclude_paper_id: Optional[str] = None,
) -> Subject:
    subj = db.query(Subject).filter(Subject.id == subject_id, Subject.school_id == school_id, Subject.is_active == True).first()
    if not subj:
        raise HTTPException(status_code=404, detail=f"Subject '{subject_id}' not found or inactive in your school.")

    if exam.start_date and exam_date_val < exam.start_date:
        raise HTTPException(status_code=400, detail=f"Paper date {exam_date_val} is before exam start date {exam.start_date}.")
    if exam.end_date and exam_date_val > exam.end_date:
        raise HTTPException(status_code=400, detail=f"Paper date {exam_date_val} is after exam end date {exam.end_date}.")

    if start_time >= end_time:
        raise HTTPException(status_code=400, detail=f"Start time ({start_time}) must be earlier than end time ({end_time}).")

    if max_marks <= 0:
        raise HTTPException(status_code=400, detail="max_marks must be greater than 0.")
    if passing_marks < 0 or passing_marks > max_marks:
        raise HTTPException(status_code=400, detail="passing_marks must be between 0 and max_marks.")
    if theory_max_marks is not None and practical_max_marks is not None:
        if abs((theory_max_marks + practical_max_marks) - max_marks) > 0.01:
            raise HTTPException(
                status_code=400,
                detail=f"theory_max_marks ({theory_max_marks}) + practical_max_marks ({practical_max_marks}) must equal max_marks ({max_marks}).",
            )

    # Check duplicate subject paper for same (exam, grade, section, subject)
    dup_q = db.query(ExamPaperDB).filter(
        ExamPaperDB.exam_id == exam.id,
        ExamPaperDB.grade == grade,
        ExamPaperDB.section == section,
        ExamPaperDB.subject_id == subject_id,
    )
    if exclude_paper_id:
        dup_q = dup_q.filter(ExamPaperDB.id != exclude_paper_id)
    if dup_q.first():
        raise HTTPException(status_code=409, detail=f"Subject '{subj.name}' is already scheduled for Class {grade}-{section} in this exam.")

    # Check overlapping exam time on same date for same (grade, section)
    same_day_q = db.query(ExamPaperDB).filter(
        ExamPaperDB.exam_id == exam.id,
        ExamPaperDB.grade == grade,
        ExamPaperDB.section == section,
        ExamPaperDB.exam_date == exam_date_val,
    )
    if exclude_paper_id:
        same_day_q = same_day_q.filter(ExamPaperDB.id != exclude_paper_id)
    for other in same_day_q.all():
        if not (end_time <= other.start_time or start_time >= other.end_time):
            raise HTTPException(
                status_code=409,
                detail=f"Schedule overlap on {exam_date_val} for Class {grade}-{section} with '{other.subject_name}' ({other.start_time}-{other.end_time}).",
            )

    return subj


# ─────────────────────────────────────────
# Request Schemas
# ─────────────────────────────────────────
class PaperCreatePayload(BaseModel):
    grade: str
    section: str = "A"
    subject_id: str
    exam_date: str
    start_time: str = "09:00"
    end_time: str = "12:00"
    max_marks: float = 100.0
    passing_marks: Optional[float] = None
    theory_max_marks: Optional[float] = None
    practical_max_marks: Optional[float] = None
    room: Optional[str] = None
    instructions: Optional[str] = None


class ExamCreatePayload(BaseModel):
    name: str
    term: str = "Term 1"
    academic_year: Optional[str] = None
    exam_type: str = "Term Exam"
    exam_code: Optional[str] = None
    grade: Optional[str] = None
    applicable_levels: Optional[List[str]] = None
    applicable_grades: Optional[List[str]] = None
    applicable_sections: Optional[List[str]] = None
    start_date: str
    end_date: Optional[str] = None
    total_marks: float = 100.0
    passing_percentage: float = 33.0
    instructions: Optional[str] = None
    papers: Optional[List[PaperCreatePayload]] = None


class ExamUpdatePayload(BaseModel):
    name: Optional[str] = None
    term: Optional[str] = None
    academic_year: Optional[str] = None
    exam_type: Optional[str] = None
    exam_code: Optional[str] = None
    applicable_levels: Optional[List[str]] = None
    applicable_grades: Optional[List[str]] = None
    applicable_sections: Optional[List[str]] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    total_marks: Optional[float] = None
    passing_percentage: Optional[float] = None
    instructions: Optional[str] = None


class DatesheetCommitRow(BaseModel):
    grade: str
    section: str = "A"
    subject_id: str
    exam_date: str
    start_time: str = "09:00"
    end_time: str = "12:00"
    max_marks: float = 100.0
    passing_marks: Optional[float] = None
    room: Optional[str] = None


class DatesheetCommitPayload(BaseModel):
    source_file_path: Optional[str] = None
    rows: List[DatesheetCommitRow]


class ReasonPayload(BaseModel):
    reason: str


class PublishResultsPayload(BaseModel):
    allow_partial: bool = False
    auto_approve: bool = True


# ─────────────────────────────────────────
# Exam CRUD Endpoints
# ─────────────────────────────────────────
@router.get("")
def list_exams(
    academic_year: Optional[str] = None,
    term: Optional[str] = None,
    curriculum_level: Optional[str] = None,
    grade: Optional[str] = None,
    section: Optional[str] = None,
    exam_type: Optional[str] = None,
    lifecycle_status: Optional[str] = None,
    search: Optional[str] = None,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    role_lower = (user.role or "").strip().lower()
    is_parent_or_student = role_lower in {"parent", "student"}

    q = db.query(Exam).filter(Exam.school_id == school_id)
    if academic_year:
        q = q.filter(Exam.academic_year == academic_year.strip())
    if term:
        q = q.filter(Exam.term == term.strip())
    if exam_type:
        q = q.filter(Exam.exam_type == exam_type.strip())
    if lifecycle_status:
        q = q.filter(Exam.lifecycle_status == lifecycle_status.strip().upper())
    if is_parent_or_student:
        q = q.filter((Exam.schedule_published == True) | (Exam.is_published == True))

    exams = q.order_by(Exam.date.desc(), Exam.created_at.desc()).all()
    out = []
    for e in exams:
        if curriculum_level and curriculum_level.strip() not in e.get_applicable_levels():
            continue
        if grade and grade.strip() not in e.get_applicable_grades() and str(e.grade or "").strip() != grade.strip():
            continue
        if section and section.strip() not in e.get_applicable_sections():
            continue
        if search:
            needle = search.strip().lower()
            if needle not in (e.name or "").lower() and needle not in (e.exam_code or "").lower():
                continue
        out.append(_serialize_exam(db, school_id, e, include_completeness=not is_parent_or_student))

    # Dynamic filter options from real school data
    all_school_exams = db.query(Exam).filter(Exam.school_id == school_id).all()
    school_ay = _get_school_ay(db, school_id)
    years = sorted({school_ay} | {e.academic_year for e in all_school_exams if e.academic_year}, reverse=True)
    terms = sorted({e.term for e in all_school_exams if e.term} | {"Term 1", "Term 2", "Annual"})
    exam_types = sorted({e.exam_type for e in all_school_exams if e.exam_type} | {"Unit Test", "Term Exam", "Pre-Board", "Annual Exam"})
    stu_rows = db.query(StudentDB.grade, StudentDB.section).filter(StudentDB.school_id == school_id, StudentDB.is_active == True).distinct().all()
    grades = sorted({str(r[0]).strip() for r in stu_rows if r[0]}, key=lambda x: (0, int(x)) if x.isdigit() else (1, x))
    sections = sorted({str(r[1]).strip() for r in stu_rows if r[1]})

    return {
        "exams": out,
        "filter_options": {
            "academic_years": years,
            "terms": terms,
            "exam_types": exam_types,
            "grades": grades,
            "sections": sections,
        },
    }


@router.post("")
def create_exam(
    payload: ExamCreatePayload,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Examination name is required.")

    ay = (payload.academic_year or _get_school_ay(db, school_id)).strip()
    start_dt = _parse_date(payload.start_date, "start_date")
    end_dt = _parse_date(payload.end_date, "end_date") if payload.end_date else start_dt
    if start_dt and end_dt and end_dt < start_dt:
        raise HTTPException(status_code=400, detail="end_date cannot be earlier than start_date.")

    dup = db.query(Exam).filter(
        Exam.school_id == school_id,
        Exam.academic_year == ay,
        Exam.term == payload.term.strip(),
        func.lower(Exam.name) == name.lower(),
    ).first()
    if dup:
        raise HTTPException(status_code=409, detail=f"Examination '{name}' already exists for {payload.term} ({ay}).")

    grades = [g.strip() for g in (payload.applicable_grades or ([payload.grade] if payload.grade else ["10"])) if g.strip()]
    sections = [s.strip() for s in (payload.applicable_sections or ["A"]) if s.strip()]
    levels = [l.strip() for l in (payload.applicable_levels or []) if l.strip()]

    ex = Exam(
        school_id=school_id,
        name=name,
        exam_code=payload.exam_code,
        term=payload.term.strip(),
        academic_year=ay,
        exam_type=payload.exam_type.strip(),
        grade=grades[0] if grades else "All",
        applicable_levels_json=json.dumps(levels),
        applicable_grades_json=json.dumps(grades),
        applicable_sections_json=json.dumps(sections),
        date=start_dt,
        start_date=start_dt,
        end_date=end_dt,
        total_marks=float(payload.total_marks or 100.0),
        passing_percentage=float(payload.passing_percentage or 33.0),
        instructions=payload.instructions,
        lifecycle_status="DRAFT",
        schedule_published=False,
        is_published=False,
        needs_review=False,
    )
    db.add(ex)
    db.flush()

    created_papers = []
    for p in (payload.papers or []):
        p_date = _parse_date(p.exam_date, "exam_date")
        pass_m = float(p.passing_marks) if p.passing_marks is not None else round(p.max_marks * ex.passing_percentage / 100.0, 2)
        subj = _validate_paper_inputs(
            db, school_id, ex, p.grade.strip(), p.section.strip(), p.subject_id,
            p_date, p.start_time, p.end_time, p.max_marks, pass_m, p.theory_max_marks, p.practical_max_marks
        )
        paper = ExamPaperDB(
            school_id=school_id,
            exam_id=ex.id,
            grade=p.grade.strip(),
            section=p.section.strip(),
            subject_id=subj.id,
            exam_date=p_date,
            start_time=p.start_time,
            end_time=p.end_time,
            max_marks=p.max_marks,
            passing_marks=pass_m,
            theory_max_marks=p.theory_max_marks,
            practical_max_marks=p.practical_max_marks,
            room_number=p.room,
            instructions=p.instructions,
            paper_status="DRAFT",
        )
        db.add(paper)
        db.flush()
        created_papers.append(_serialize_paper(paper))

    db.commit()
    db.refresh(ex)
    _audit(db, school_id, user, "exam.create", "exam", ex.id, {"name": ex.name, "academic_year": ay, "papers": len(created_papers)})
    return {"status": "ok", "exam": _serialize_exam(db, school_id, ex), "papers": created_papers}


@router.get("/{exam_id}")
def get_exam_details(
    exam_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")

    role_lower = (user.role or "").strip().lower()
    if role_lower in {"parent", "student"} and not (ex.schedule_published or ex.is_published):
        raise HTTPException(status_code=403, detail="This examination schedule has not been published yet.")

    papers = (
        db.query(ExamPaperDB)
        .filter(ExamPaperDB.school_id == school_id, ExamPaperDB.exam_id == ex.id)
        .order_by(ExamPaperDB.exam_date.asc(), ExamPaperDB.start_time.asc(), ExamPaperDB.grade.asc())
        .all()
    )
    return {
        "exam": _serialize_exam(db, school_id, ex, include_completeness=role_lower not in {"parent", "student"}),
        "papers": [_enrich_paper(db, school_id, ex, p) if role_lower not in {"parent", "student"} else _serialize_paper(p) for p in papers],
    }


@router.put("/{exam_id}")
def update_exam(
    exam_id: str,
    payload: ExamUpdatePayload,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")

    if payload.name is not None:
        ex.name = payload.name.strip()
    if payload.term is not None:
        ex.term = payload.term.strip()
    if payload.academic_year is not None:
        ex.academic_year = payload.academic_year.strip()
    if payload.exam_type is not None:
        ex.exam_type = payload.exam_type.strip()
    if payload.exam_code is not None:
        ex.exam_code = payload.exam_code
    if payload.applicable_levels is not None:
        ex.applicable_levels_json = json.dumps(payload.applicable_levels)
    if payload.applicable_grades is not None:
        ex.applicable_grades_json = json.dumps(payload.applicable_grades)
        if payload.applicable_grades:
            ex.grade = payload.applicable_grades[0]
    if payload.applicable_sections is not None:
        ex.applicable_sections_json = json.dumps(payload.applicable_sections)
    if payload.start_date is not None:
        ex.start_date = _parse_date(payload.start_date, "start_date")
        ex.date = ex.start_date
    if payload.end_date is not None:
        ex.end_date = _parse_date(payload.end_date, "end_date")
    if ex.start_date and ex.end_date and ex.end_date < ex.start_date:
        raise HTTPException(status_code=400, detail="end_date cannot be earlier than start_date.")
    if payload.total_marks is not None:
        ex.total_marks = float(payload.total_marks)
    if payload.passing_percentage is not None:
        ex.passing_percentage = float(payload.passing_percentage)
    if payload.instructions is not None:
        ex.instructions = payload.instructions

    db.commit()
    db.refresh(ex)
    return {"status": "ok", "exam": _serialize_exam(db, school_id, ex)}


@router.delete("/{exam_id}")
def delete_exam(
    exam_id: str,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")
    if ex.is_published or (ex.lifecycle_status or "").upper() == "RESULTS_PUBLISHED":
        raise HTTPException(status_code=400, detail="Cannot delete a published examination. Reopen results first.")
    db.query(Mark).filter(Mark.exam_id == ex.id, Mark.school_id == school_id).delete()
    db.query(ExamPaperDB).filter(ExamPaperDB.exam_id == ex.id, ExamPaperDB.school_id == school_id).delete()
    db.query(DatesheetDB).filter(DatesheetDB.exam_id == ex.id, DatesheetDB.school_id == school_id).delete()
    db.delete(ex)
    db.commit()
    return {"status": "ok", "message": f"Examination '{ex.name}' deleted."}


# ─────────────────────────────────────────
# Subject Paper CRUD
# ─────────────────────────────────────────
@router.get("/{exam_id}/papers")
def list_exam_papers(
    exam_id: str,
    grade: Optional[str] = None,
    section: Optional[str] = None,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")
    role_lower = (user.role or "").strip().lower()
    if role_lower in {"parent", "student"} and not (ex.schedule_published or ex.is_published):
        raise HTTPException(status_code=403, detail="Schedule has not been published yet.")

    q = db.query(ExamPaperDB).filter(ExamPaperDB.school_id == school_id, ExamPaperDB.exam_id == exam_id)
    if grade:
        q = q.filter(ExamPaperDB.grade == grade.strip())
    if section:
        q = q.filter(ExamPaperDB.section == section.strip())
    papers = q.order_by(ExamPaperDB.exam_date.asc(), ExamPaperDB.start_time.asc()).all()
    return {"papers": [_serialize_paper(p) for p in papers]}


@router.post("/{exam_id}/papers")
def add_exam_paper(
    exam_id: str,
    payload: PaperCreatePayload,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")

    p_date = _parse_date(payload.exam_date, "exam_date")
    pass_m = float(payload.passing_marks) if payload.passing_marks is not None else round(payload.max_marks * (ex.passing_percentage or 33.0) / 100.0, 2)
    subj = _validate_paper_inputs(
        db, school_id, ex, payload.grade.strip(), payload.section.strip(), payload.subject_id,
        p_date, payload.start_time, payload.end_time, payload.max_marks, pass_m,
        payload.theory_max_marks, payload.practical_max_marks
    )
    initial_status = "MARKS_ENTRY_OPEN" if (ex.lifecycle_status or "").upper() == "MARKS_ENTRY_OPEN" else "DRAFT"
    paper = ExamPaperDB(
        school_id=school_id,
        exam_id=ex.id,
        grade=payload.grade.strip(),
        section=payload.section.strip(),
        subject_id=subj.id,
        exam_date=p_date,
        start_time=payload.start_time,
        end_time=payload.end_time,
        max_marks=payload.max_marks,
        passing_marks=pass_m,
        theory_max_marks=payload.theory_max_marks,
        practical_max_marks=payload.practical_max_marks,
        room_number=payload.room,
        instructions=payload.instructions,
        paper_status=initial_status,
    )
    db.add(paper)
    db.commit()
    db.refresh(paper)
    return {"status": "ok", "paper": _serialize_paper(paper)}


@router.put("/{exam_id}/papers/{paper_id}")
def update_exam_paper(
    exam_id: str,
    paper_id: str,
    payload: PaperCreatePayload,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    paper = db.query(ExamPaperDB).filter(ExamPaperDB.id == paper_id, ExamPaperDB.exam_id == exam_id, ExamPaperDB.school_id == school_id).first()
    if not ex or not paper:
        raise HTTPException(status_code=404, detail="Examination or paper not found")
    if (paper.paper_status or "").upper() in {"PUBLISHED"}:
        raise HTTPException(status_code=400, detail="Published paper cannot be modified. Reopen results first.")

    p_date = _parse_date(payload.exam_date, "exam_date")
    pass_m = float(payload.passing_marks) if payload.passing_marks is not None else round(payload.max_marks * (ex.passing_percentage or 33.0) / 100.0, 2)
    subj = _validate_paper_inputs(
        db, school_id, ex, payload.grade.strip(), payload.section.strip(), payload.subject_id,
        p_date, payload.start_time, payload.end_time, payload.max_marks, pass_m,
        payload.theory_max_marks, payload.practical_max_marks, exclude_paper_id=paper_id
    )
    paper.grade = payload.grade.strip()
    paper.section = payload.section.strip()
    paper.subject_id = subj.id
    paper.exam_date = p_date
    paper.start_time = payload.start_time
    paper.end_time = payload.end_time
    paper.max_marks = payload.max_marks
    paper.passing_marks = pass_m
    paper.theory_max_marks = payload.theory_max_marks
    paper.practical_max_marks = payload.practical_max_marks
    paper.room_number = payload.room
    paper.instructions = payload.instructions
    db.commit()
    db.refresh(paper)
    return {"status": "ok", "paper": _serialize_paper(paper)}


@router.delete("/{exam_id}/papers/{paper_id}")
def delete_exam_paper(
    exam_id: str,
    paper_id: str,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    paper = db.query(ExamPaperDB).filter(ExamPaperDB.id == paper_id, ExamPaperDB.exam_id == exam_id, ExamPaperDB.school_id == school_id).first()
    if not paper:
        raise HTTPException(status_code=404, detail="Paper not found")
    if (paper.paper_status or "").upper() in {"APPROVED", "PUBLISHED"}:
        raise HTTPException(status_code=400, detail="Cannot delete an approved or published paper.")
    has_entered = db.query(Mark).filter(Mark.exam_id == exam_id, Mark.subject_id == paper.subject_id, Mark.entry_status == "ENTERED").first()
    if has_entered:
        raise HTTPException(status_code=400, detail="Cannot delete paper with entered student marks.")
    db.delete(paper)
    db.commit()
    return {"status": "ok"}


# ─────────────────────────────────────────
# Datesheet Upload, Commit & Printable HTML
# ─────────────────────────────────────────
@router.post("/{exam_id}/datesheet/parse")
async def parse_exam_datesheet(
    exam_id: str,
    file: UploadFile = File(...),
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    try:
        preview = parse_datesheet_document(
            file_bytes=raw_bytes,
            filename=file.filename or "datesheet.pdf",
            db=db,
            school_id=school_id,
            default_grades=ex.get_applicable_grades() or [ex.grade or "10"],
            default_sections=ex.get_applicable_sections() or ["A"],
        )
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))

    # Persist source file cleanly
    upload_dir = Path(__file__).resolve().parent.parent / "static" / "uploads" / "datesheets"
    upload_dir.mkdir(parents=True, exist_ok=True)
    safe_name = f"{uuid.uuid4().hex}_{(file.filename or 'datesheet').replace(' ', '_')}"
    dest = upload_dir / safe_name
    dest.write_bytes(raw_bytes)
    preview["source_file_path"] = f"/static/uploads/datesheets/{safe_name}"
    return preview


@router.post("/{exam_id}/datesheet/commit")
def commit_exam_datesheet(
    exam_id: str,
    payload: DatesheetCommitPayload,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")
    if not payload.rows:
        raise HTTPException(status_code=400, detail="No paper rows provided to commit.")

    created = []
    for row in payload.rows:
        p_date = _parse_date(row.exam_date, "exam_date")
        pass_m = float(row.passing_marks) if row.passing_marks is not None else round(row.max_marks * (ex.passing_percentage or 33.0) / 100.0, 2)
        subj = _validate_paper_inputs(
            db, school_id, ex, row.grade.strip(), row.section.strip(), row.subject_id,
            p_date, row.start_time, row.end_time, row.max_marks, pass_m, None, None
        )
        paper = ExamPaperDB(
            school_id=school_id,
            exam_id=ex.id,
            grade=row.grade.strip(),
            section=row.section.strip(),
            subject_id=subj.id,
            exam_date=p_date,
            start_time=row.start_time,
            end_time=row.end_time,
            max_marks=row.max_marks,
            passing_marks=pass_m,
            room_number=row.room,
            paper_status="DRAFT",
        )
        db.add(paper)
        db.flush()
        created.append(_serialize_paper(paper))

    # Sync DatesheetDB record
    app_grades = ex.get_applicable_grades()
    app_sections = ex.get_applicable_sections()
    ds = DatesheetDB(
        school_id=school_id,
        exam_id=ex.id,
        title=f"{ex.name} ({ex.term})",
        grade=app_grades[0] if len(app_grades) == 1 else (ex.grade or "ALL"),
        section=app_sections[0] if len(app_sections) == 1 else "ALL",
        academic_year=ex.academic_year,
        source_file_path=payload.source_file_path,
        is_published=bool(ex.schedule_published),
        created_by=user.id,
    )
    db.add(ds)
    db.flush()
    for idx, c in enumerate(created):
        db.add(DatesheetEntryDB(
            datesheet_id=ds.id,
            exam_date=_parse_date(c["exam_date"]),
            subject_name=c["subject_name"],
            subject_code=c.get("subject_code"),
            start_time=c["start_time"],
            end_time=c["end_time"],
            venue=c.get("room"),
            sort_order=idx,
        ))
    db.commit()
    return {"status": "ok", "created_count": len(created), "papers": created}


@router.get("/{exam_id}/datesheet/printable", response_class=HTMLResponse)
def get_printable_datesheet(
    exam_id: str,
    grade: Optional[str] = None,
    section: Optional[str] = None,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")
    role_lower = (user.role or "").strip().lower()
    if role_lower in {"parent", "student"} and not (ex.schedule_published or ex.is_published):
        raise HTTPException(status_code=403, detail="Datesheet has not been published yet.")

    q = db.query(ExamPaperDB).filter(ExamPaperDB.school_id == school_id, ExamPaperDB.exam_id == exam_id)
    if grade:
        q = q.filter(ExamPaperDB.grade == grade.strip())
    if section:
        q = q.filter(ExamPaperDB.section == section.strip())
    papers = q.all()
    school = db.query(SchoolDB).filter(SchoolDB.id == school_id).first()
    return HTMLResponse(content=render_printable_datesheet_html(school, ex, papers))


# ─────────────────────────────────────────
# Lifecycle Transitions & Marks Review
# ─────────────────────────────────────────
@router.post("/{exam_id}/publish-schedule")
def publish_exam_schedule(
    exam_id: str,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")
    papers = db.query(ExamPaperDB).filter(ExamPaperDB.school_id == school_id, ExamPaperDB.exam_id == exam_id).all()
    if not papers:
        raise HTTPException(status_code=400, detail="Add at least one subject paper before publishing the schedule.")
    if ex.schedule_published:
        return {"status": "ok", "already_published": True, "lifecycle_status": ex.lifecycle_status, "schedule_published": True}

    ex.schedule_published = True
    ex.schedule_published_at = datetime.now(timezone.utc)
    if (ex.lifecycle_status or "DRAFT").upper() == "DRAFT":
        ex.lifecycle_status = "SCHEDULE_PUBLISHED"

    for ds in db.query(DatesheetDB).filter(DatesheetDB.exam_id == ex.id, DatesheetDB.school_id == school_id).all():
        ds.is_published = True
    db.commit()

    # Notify parents, Class Teachers, and Subject Teachers of applicable classes
    try:
        from services.notification_service import notify_parents_of_student, create_in_app_notification
        from models.teacher_assignment_db import TeacherAssignmentDB

        grades = {p.grade for p in papers}
        students = db.query(StudentDB).filter(StudentDB.school_id == school_id, StudentDB.grade.in_(grades), StudentDB.is_active == True).all()
        for st in students:
            notify_parents_of_student(
                db=db, student_id=str(st.id), school_id=school_id,
                title=f"📅 Exam Datesheet Published: {ex.name}",
                message=f"The examination schedule for {ex.name} ({ex.term}) is now available in your Parent Portal.",
                event_type="DATESHEET_PUBLISHED",
                payload={"exam_id": str(ex.id), "screen": "datesheet", "type": "DATESHEET_PUBLISHED"},
            )

        class_pairs = {(str(p.grade or "").strip(), str(p.section or "").strip().upper()) for p in papers}
        subj_triples = {(str(p.grade or "").strip(), str(p.section or "").strip().upper(), str(p.subject_id)) for p in papers if p.subject_id}
        teacher_ids = set()

        for g, sec in class_pairs:
            ct_rows = db.query(TeacherAssignmentDB).filter(
                TeacherAssignmentDB.school_id == school_id,
                TeacherAssignmentDB.academic_year == ex.academic_year,
                TeacherAssignmentDB.is_active == True,
                func.upper(func.trim(TeacherAssignmentDB.grade)) == g.upper(),
                func.upper(func.trim(TeacherAssignmentDB.section)) == sec,
                func.lower(TeacherAssignmentDB.role_type) == "classteacher",
            ).all()
            if not ct_rows:
                ct_rows = db.query(TeacherAssignmentDB).filter(
                    TeacherAssignmentDB.school_id == school_id,
                    TeacherAssignmentDB.is_active == True,
                    func.upper(func.trim(TeacherAssignmentDB.grade)) == g.upper(),
                    func.upper(func.trim(TeacherAssignmentDB.section)) == sec,
                    func.lower(TeacherAssignmentDB.role_type) == "classteacher",
                ).all()
            teacher_ids.update(str(ta.teacher_user_id) for ta in ct_rows)

        for g, sec, sub_id in subj_triples:
            st_rows = db.query(TeacherAssignmentDB).filter(
                TeacherAssignmentDB.school_id == school_id,
                TeacherAssignmentDB.academic_year == ex.academic_year,
                TeacherAssignmentDB.is_active == True,
                func.upper(func.trim(TeacherAssignmentDB.grade)) == g.upper(),
                func.upper(func.trim(TeacherAssignmentDB.section)) == sec,
                TeacherAssignmentDB.subject_id == sub_id,
                func.lower(TeacherAssignmentDB.role_type) == "subjectteacher",
            ).all()
            if not st_rows:
                st_rows = db.query(TeacherAssignmentDB).filter(
                    TeacherAssignmentDB.school_id == school_id,
                    TeacherAssignmentDB.is_active == True,
                    func.upper(func.trim(TeacherAssignmentDB.grade)) == g.upper(),
                    func.upper(func.trim(TeacherAssignmentDB.section)) == sec,
                    TeacherAssignmentDB.subject_id == sub_id,
                    func.lower(TeacherAssignmentDB.role_type) == "subjectteacher",
                ).all()
            teacher_ids.update(str(ta.teacher_user_id) for ta in st_rows)

        teacher_ids.discard(str(user.id))
        for tid in teacher_ids:
            create_in_app_notification(
                db=db,
                school_id=school_id,
                user_id=tid,
                title=f"📅 Datesheet Published: {ex.name}",
                message=f"The examination datesheet for {ex.name} ({ex.term}) has been published. View your class and subject schedule in Datesheet.",
                event_type="DATESHEET_PUBLISHED",
                payload={"exam_id": str(ex.id), "screen": "datesheet", "type": "DATESHEET_PUBLISHED"},
            )
    except Exception:
        pass

    _audit(db, school_id, user, "exam.publish_schedule", "exam", ex.id, {"papers": len(papers)})
    return {"status": "ok", "lifecycle_status": ex.lifecycle_status, "schedule_published": True}


@router.post("/{exam_id}/open-marks-entry")
def open_marks_entry(
    exam_id: str,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")
    if ex.is_published:
        raise HTTPException(status_code=400, detail="Results are already published. Reopen results first.")
    ex.lifecycle_status = "MARKS_ENTRY_OPEN"
    papers = db.query(ExamPaperDB).filter(ExamPaperDB.school_id == school_id, ExamPaperDB.exam_id == exam_id).all()
    for p in papers:
        if (p.paper_status or "DRAFT").upper() == "DRAFT":
            p.paper_status = "MARKS_ENTRY_OPEN"
    db.commit()
    _audit(db, school_id, user, "exam.open_marks_entry", "exam", ex.id, {})
    return {"status": "ok", "lifecycle_status": ex.lifecycle_status}


@router.post("/{exam_id}/papers/{paper_id}/submit")
def submit_paper_marks(
    exam_id: str,
    paper_id: str,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    paper = db.query(ExamPaperDB).filter(ExamPaperDB.id == paper_id, ExamPaperDB.exam_id == exam_id, ExamPaperDB.school_id == school_id).first()
    if not ex or not paper:
        raise HTTPException(status_code=404, detail="Examination or paper not found")

    auth_role = check_paper_marks_authorization(
        db=db,
        user=user,
        grade=paper.grade,
        section=paper.section,
        subject_id=str(paper.subject_id),
        academic_year=ex.academic_year,
    )

    if (paper.paper_status or "").upper() in {"APPROVED", "PUBLISHED"}:
        raise HTTPException(status_code=400, detail="Paper is already approved or published.")

    enriched = _enrich_paper(db, school_id, ex, paper)
    pending_cnt = enriched["marks_stats"]["pending_count"]
    if pending_cnt > 0:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot submit '{paper.subject_name}' for review: {pending_cnt} student(s) still have pending marks. Save all marks first.",
        )

    paper.paper_status = "SUBMITTED"
    paper.return_reason = None
    paper.submitted_by = user.id
    paper.submitted_at = datetime.now(timezone.utc)
    if (ex.lifecycle_status or "").upper() in {"DRAFT", "SCHEDULE_PUBLISHED", "MARKS_ENTRY_OPEN"}:
        ex.lifecycle_status = "UNDER_REVIEW"

    db.query(Mark).filter(
        Mark.school_id == school_id,
        Mark.exam_id == exam_id,
        Mark.subject_id == paper.subject_id,
    ).update({"review_status": "SUBMITTED"}, synchronize_session=False)

    db.commit()
    _audit(db, school_id, user, "exam_paper.submit", "exam_paper", paper.id, {"exam_id": exam_id, "authorization_role": auth_role})
    return {"status": "ok", "paper": _serialize_paper(paper)}


@router.post("/{exam_id}/submit-class-ready")
def submit_class_ready_papers(
    exam_id: str,
    grade: str = Query(...),
    section: str = Query(...),
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    """
    Submit all complete, authorized papers in (grade, section) for Admin review.
    Never submits papers with pending student marks.
    """
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")

    papers = (
        db.query(ExamPaperDB)
        .filter(
            ExamPaperDB.school_id == school_id,
            ExamPaperDB.exam_id == exam_id,
            ExamPaperDB.grade == grade.strip(),
            ExamPaperDB.section == section.strip(),
        )
        .all()
    )
    submitted_ids = []
    skipped_incomplete = []
    now_dt = datetime.now(timezone.utc)

    for p in papers:
        if (p.paper_status or "").upper() in {"SUBMITTED", "APPROVED", "PUBLISHED"}:
            continue
        try:
            check_paper_marks_authorization(db, user, p.grade, p.section, str(p.subject_id), ex.academic_year)
        except HTTPException:
            continue
        enriched = _enrich_paper(db, school_id, ex, p)
        if enriched["marks_stats"]["pending_count"] > 0:
            skipped_incomplete.append({"paper_id": str(p.id), "subject_name": p.subject_name, "pending": enriched["marks_stats"]["pending_count"]})
            continue
        p.paper_status = "SUBMITTED"
        p.return_reason = None
        p.submitted_by = user.id
        p.submitted_at = now_dt
        db.query(Mark).filter(
            Mark.school_id == school_id,
            Mark.exam_id == exam_id,
            Mark.subject_id == p.subject_id,
        ).update({"review_status": "SUBMITTED"}, synchronize_session=False)
        submitted_ids.append(str(p.id))

    if submitted_ids and (ex.lifecycle_status or "").upper() in {"DRAFT", "SCHEDULE_PUBLISHED", "MARKS_ENTRY_OPEN"}:
        ex.lifecycle_status = "UNDER_REVIEW"

    db.commit()
    _audit(db, school_id, user, "exam.submit_class_ready", "exam", exam_id, {"grade": grade, "section": section, "submitted_count": len(submitted_ids)})
    return {"status": "ok", "submitted_count": len(submitted_ids), "skipped_incomplete": skipped_incomplete}


@router.post("/{exam_id}/papers/{paper_id}/return")
def return_paper_marks(
    exam_id: str,
    paper_id: str,
    payload: ReasonPayload,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="A return reason is required.")
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    paper = db.query(ExamPaperDB).filter(ExamPaperDB.id == paper_id, ExamPaperDB.exam_id == exam_id, ExamPaperDB.school_id == school_id).first()
    if not ex or not paper:
        raise HTTPException(status_code=404, detail="Examination or paper not found")

    paper.paper_status = "RETURNED"
    paper.return_reason = reason
    ex.lifecycle_status = "MARKS_ENTRY_OPEN"
    db.query(Mark).filter(
        Mark.school_id == school_id,
        Mark.exam_id == exam_id,
        Mark.subject_id == paper.subject_id,
    ).update({"review_status": "RETURNED"}, synchronize_session=False)
    db.commit()
    _audit(db, school_id, user, "exam_paper.return", "exam_paper", paper.id, {"reason": reason})
    return {"status": "ok", "paper": _serialize_paper(paper)}


@router.post("/{exam_id}/papers/{paper_id}/approve")
def approve_paper_marks(
    exam_id: str,
    paper_id: str,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    paper = db.query(ExamPaperDB).filter(ExamPaperDB.id == paper_id, ExamPaperDB.exam_id == exam_id, ExamPaperDB.school_id == school_id).first()
    if not ex or not paper:
        raise HTTPException(status_code=404, detail="Examination or paper not found")

    paper.paper_status = "APPROVED"
    paper.return_reason = None
    paper.approved_by = user.id
    paper.approved_at = datetime.now(timezone.utc)
    db.query(Mark).filter(
        Mark.school_id == school_id,
        Mark.exam_id == exam_id,
        Mark.subject_id == paper.subject_id,
    ).update({"review_status": "APPROVED"}, synchronize_session=False)

    # Check if all papers in exam are now approved
    remaining = db.query(ExamPaperDB).filter(
        ExamPaperDB.exam_id == exam_id,
        ExamPaperDB.school_id == school_id,
        ExamPaperDB.paper_status.notin_(["APPROVED", "PUBLISHED"]),
    ).count()
    if remaining == 0:
        ex.lifecycle_status = "RESULTS_APPROVED"

    db.commit()
    _audit(db, school_id, user, "exam_paper.approve", "exam_paper", paper.id, {"exam_id": exam_id})
    return {"status": "ok", "paper": _serialize_paper(paper), "exam_lifecycle_status": ex.lifecycle_status}


@router.post("/{exam_id}/publish-results")
def publish_exam_results(
    exam_id: str,
    payload: Optional[PublishResultsPayload] = None,
    background_tasks: BackgroundTasks = None,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")

    opts = payload or PublishResultsPayload()
    if ex.is_published:
        return {"status": "ok", "already_published": True, "lifecycle_status": ex.lifecycle_status, "is_published": True}
    stats = _compute_exam_completeness(db, school_id, ex)
    if stats["paper_count"] == 0:
        raise HTTPException(status_code=400, detail="Cannot publish results for an examination with no subject papers.")
    if not opts.allow_partial and not stats["all_marks_complete"]:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot publish incomplete marks: {stats['pending_count']} student mark(s) are still PENDING.",
        )

    papers = db.query(ExamPaperDB).filter(ExamPaperDB.school_id == school_id, ExamPaperDB.exam_id == exam_id).all()
    unapproved = [p for p in papers if (p.paper_status or "").upper() not in {"APPROVED", "PUBLISHED"}]
    if unapproved and not opts.auto_approve:
        raise HTTPException(
            status_code=400,
            detail=f"{len(unapproved)} paper(s) are not yet approved. Approve all papers before publishing results.",
        )

    now_dt = datetime.now(timezone.utc)
    for p in papers:
        p.paper_status = "PUBLISHED"
        if not p.approved_at:
            p.approved_by = user.id
            p.approved_at = now_dt

    db.query(Mark).filter(Mark.school_id == school_id, Mark.exam_id == exam_id).update(
        {"review_status": "PUBLISHED"}, synchronize_session=False
    )

    ex.is_published = True
    ex.schedule_published = True
    ex.lifecycle_status = "RESULTS_PUBLISHED"
    ex.results_published_at = now_dt
    db.commit()

    try:
        run_risk_evaluation(db, school_id)
    except Exception:
        pass

    try:
        from services.notification_service import notify_parents_of_student, create_in_app_notification
        from models.teacher_assignment_db import TeacherAssignmentDB
        from db.session import SessionLocal

        grades = {p.grade for p in papers}
        student_ids = [
            str(st.id)
            for st in db.query(StudentDB.id).filter(
                StudentDB.school_id == school_id,
                StudentDB.grade.in_(grades),
                StudentDB.is_active == True,
            ).all()
        ]
        exam_name_snap = ex.name
        exam_term_snap = ex.term
        exam_id_snap = str(ex.id)

        def _notify_parents_bg():
            bg_db = SessionLocal()
            try:
                for st_id in student_ids:
                    notify_parents_of_student(
                        db=bg_db,
                        student_id=st_id,
                        school_id=school_id,
                        title=f"📊 Exam Results Published: {exam_name_snap}",
                        message=f"Results for {exam_name_snap} ({exam_term_snap}) have been published. View the report card in your Parent Portal.",
                        event_type="RESULTS_PUBLISHED",
                        payload={"exam_id": exam_id_snap, "student_id": st_id, "screen": "report", "type": "RESULTS_PUBLISHED"},
                    )
            finally:
                bg_db.close()

        if background_tasks is not None:
            background_tasks.add_task(_notify_parents_bg)
        else:
            _notify_parents_bg()

        # Notify Class Teachers & Subject Teachers for the exam's classes/subjects
        class_pairs = {(str(p.grade or "").strip(), str(p.section or "").strip().upper()) for p in papers}
        subj_triples = {(str(p.grade or "").strip(), str(p.section or "").strip().upper(), str(p.subject_id)) for p in papers if p.subject_id}
        teacher_ids = set()

        for g, sec in class_pairs:
            ct_rows = db.query(TeacherAssignmentDB).filter(
                TeacherAssignmentDB.school_id == school_id,
                TeacherAssignmentDB.academic_year == ex.academic_year,
                TeacherAssignmentDB.is_active == True,
                func.upper(func.trim(TeacherAssignmentDB.grade)) == g.upper(),
                func.upper(func.trim(TeacherAssignmentDB.section)) == sec,
                func.lower(TeacherAssignmentDB.role_type) == "classteacher",
            ).all()
            if not ct_rows:
                ct_rows = db.query(TeacherAssignmentDB).filter(
                    TeacherAssignmentDB.school_id == school_id,
                    TeacherAssignmentDB.is_active == True,
                    func.upper(func.trim(TeacherAssignmentDB.grade)) == g.upper(),
                    func.upper(func.trim(TeacherAssignmentDB.section)) == sec,
                    func.lower(TeacherAssignmentDB.role_type) == "classteacher",
                ).all()
            teacher_ids.update(str(ta.teacher_user_id) for ta in ct_rows)

        for g, sec, sub_id in subj_triples:
            st_rows = db.query(TeacherAssignmentDB).filter(
                TeacherAssignmentDB.school_id == school_id,
                TeacherAssignmentDB.academic_year == ex.academic_year,
                TeacherAssignmentDB.is_active == True,
                func.upper(func.trim(TeacherAssignmentDB.grade)) == g.upper(),
                func.upper(func.trim(TeacherAssignmentDB.section)) == sec,
                TeacherAssignmentDB.subject_id == sub_id,
                func.lower(TeacherAssignmentDB.role_type) == "subjectteacher",
            ).all()
            if not st_rows:
                st_rows = db.query(TeacherAssignmentDB).filter(
                    TeacherAssignmentDB.school_id == school_id,
                    TeacherAssignmentDB.is_active == True,
                    func.upper(func.trim(TeacherAssignmentDB.grade)) == g.upper(),
                    func.upper(func.trim(TeacherAssignmentDB.section)) == sec,
                    TeacherAssignmentDB.subject_id == sub_id,
                    func.lower(TeacherAssignmentDB.role_type) == "subjectteacher",
                ).all()
            teacher_ids.update(str(ta.teacher_user_id) for ta in st_rows)

        teacher_ids.discard(str(user.id))
        for tid in teacher_ids:
            create_in_app_notification(
                db=db,
                school_id=school_id,
                user_id=tid,
                title=f"📊 Exam Results Published: {ex.name}",
                message=f"Results for {ex.name} ({ex.term}) have been published. You can now view student results in your portal.",
                event_type="RESULTS_PUBLISHED",
                payload={"exam_id": str(ex.id)},
            )
    except Exception:
        pass

    _audit(db, school_id, user, "exam.publish_results", "exam", ex.id, {"stats": stats})
    return {"status": "ok", "lifecycle_status": ex.lifecycle_status, "is_published": True}


@router.post("/{exam_id}/reopen-results")
def reopen_exam_results(
    exam_id: str,
    payload: ReasonPayload,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    reason = (payload.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="An audit reason is required to reopen results.")
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")

    ex.is_published = False
    ex.lifecycle_status = "MARKS_ENTRY_OPEN"
    db.query(ExamPaperDB).filter(ExamPaperDB.exam_id == exam_id, ExamPaperDB.school_id == school_id).update(
        {"paper_status": "MARKS_ENTRY_OPEN"}, synchronize_session=False
    )
    db.query(Mark).filter(Mark.exam_id == exam_id, Mark.school_id == school_id).update(
        {"review_status": "DRAFT"}, synchronize_session=False
    )
    db.commit()
    _audit(db, school_id, user, "exam.reopen_results", "exam", ex.id, {"reason": reason})
    return {"status": "ok", "lifecycle_status": ex.lifecycle_status, "is_published": False}


# ─────────────────────────────────────────
# Exam Results & Student-Safe Classification
# ─────────────────────────────────────────
@router.get("/{exam_id}/results")
def get_exam_results(
    exam_id: str,
    grade: Optional[str] = None,
    section: Optional[str] = None,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")

    role_lower = (user.role or "").strip().lower()
    if role_lower in {"parent", "student"} and not bool(ex.is_published):
        raise HTTPException(status_code=403, detail="Results have not been published yet.")

    total_exam_papers = (
        db.query(ExamPaperDB)
        .filter(ExamPaperDB.school_id == school_id, ExamPaperDB.exam_id == exam_id)
        .count()
    )

    paper_q = db.query(ExamPaperDB).filter(ExamPaperDB.school_id == school_id, ExamPaperDB.exam_id == exam_id)
    if grade:
        paper_q = paper_q.filter(func.upper(func.trim(ExamPaperDB.grade)) == grade.strip().upper())
    if section:
        paper_q = paper_q.filter(func.upper(func.trim(ExamPaperDB.section)) == section.strip().upper())
    papers = paper_q.all()

    papers_by_class: Dict[tuple, List[ExamPaperDB]] = {}
    for p in papers:
        cls_key = (str(p.grade or "").strip().upper(), str(p.section or "").strip().upper())
        papers_by_class.setdefault(cls_key, []).append(p)

    # Results must strictly reflect classes for which this exam was created.
    if total_exam_papers > 0 and not papers:
        return {
            "exam": _serialize_exam(db, school_id, ex, include_completeness=False),
            "results": [],
        }

    app_grades = [str(g).strip().upper() for g in (ex.get_applicable_grades() or []) if str(g).strip()]
    app_sections = [str(s).strip().upper() for s in (ex.get_applicable_sections() or []) if str(s).strip()]

    if total_exam_papers == 0:
        if grade and app_grades and grade.strip().upper() not in app_grades:
            return {
                "exam": _serialize_exam(db, school_id, ex, include_completeness=False),
                "results": [],
            }
        if section and app_sections and section.strip().upper() not in app_sections:
            return {
                "exam": _serialize_exam(db, school_id, ex, include_completeness=False),
                "results": [],
            }
        if not app_grades:
            return {
                "exam": _serialize_exam(db, school_id, ex, include_completeness=False),
                "results": [],
            }

    target_grades = sorted({k[0] for k in papers_by_class.keys()}) if papers else app_grades
    st_q = db.query(StudentDB).filter(StudentDB.school_id == school_id, StudentDB.is_active == True)
    if grade:
        st_q = st_q.filter(func.upper(func.trim(StudentDB.grade)) == grade.strip().upper())
    elif target_grades:
        st_q = st_q.filter(func.upper(func.trim(StudentDB.grade)).in_(target_grades))
    if section:
        st_q = st_q.filter(func.upper(func.trim(StudentDB.section)) == section.strip().upper())
    students = st_q.order_by(StudentDB.grade.asc(), StudentDB.section.asc(), StudentDB.roll_no.asc(), StudentDB.name.asc()).all()

    if total_exam_papers > 0:
        students = [
            s for s in students
            if (str(s.grade or "").strip().upper(), str(s.section or "").strip().upper()) in papers_by_class
        ]
    elif app_sections:
        students = [
            s for s in students
            if str(s.section or "").strip().upper() in app_sections
        ]

    st_ids = [s.id for s in students]
    all_marks = db.query(Mark).filter(Mark.school_id == school_id, Mark.exam_id == exam_id, Mark.student_id.in_(st_ids)).all() if st_ids else []
    marks_by_st_subj: Dict[tuple, Mark] = {(str(m.student_id), str(m.subject_id)): m for m in all_marks}
    eligible_by_paper = {
        str(p.id): {str(s.id) for s in resolve_eligible_students_for_subject(db, school_id, p.grade, p.section, p.subject)}
        for p in papers
    }

    results = []
    for st in students:
        cls_papers = papers_by_class.get((str(st.grade or "").strip().upper(), str(st.section or "").strip().upper()), [])
        total_obt = 0.0
        total_max = 0.0
        entered_cnt = 0
        absent_cnt = 0
        exempted_cnt = 0
        pending_cnt = 0
        failed_any = False
        subj_breakdown = []

        if cls_papers:
            for p in cls_papers:
                if str(st.id) not in eligible_by_paper.get(str(p.id), set()):
                    continue
                m = marks_by_st_subj.get((str(st.id), str(p.subject_id)))
                status = (getattr(m, "entry_status", None) or "ENTERED").upper() if m else "PENDING"
                if status == "ENTERED" and m:
                    entered_cnt += 1
                    obt = float(m.marks_obtained or 0.0)
                    mx = float(p.max_marks or m.max_marks or 100.0)
                    total_obt += obt
                    total_max += mx
                    if obt < float(p.passing_marks or 0.0):
                        failed_any = True
                    subj_breakdown.append({
                        "subject_id": str(p.subject_id),
                        "subject_name": p.subject_name,
                        "marks_obtained": obt,
                        "max_marks": mx,
                        "passing_marks": p.passing_marks,
                        "grade_letter": m.grade_letter or _calculate_grade(obt, mx, p.passing_marks),
                        "entry_status": "ENTERED",
                    })
                elif status == "ABSENT":
                    absent_cnt += 1
                    failed_any = True
                    subj_breakdown.append({
                        "subject_id": str(p.subject_id),
                        "subject_name": p.subject_name,
                        "marks_obtained": None,
                        "max_marks": p.max_marks,
                        "passing_marks": p.passing_marks,
                        "grade_letter": "AB",
                        "entry_status": "ABSENT",
                    })
                elif status == "EXEMPTED":
                    exempted_cnt += 1
                    subj_breakdown.append({
                        "subject_id": str(p.subject_id),
                        "subject_name": p.subject_name,
                        "marks_obtained": None,
                        "max_marks": p.max_marks,
                        "passing_marks": p.passing_marks,
                        "grade_letter": "EX",
                        "entry_status": "EXEMPTED",
                    })
                else:
                    pending_cnt += 1
                    subj_breakdown.append({
                        "subject_id": str(p.subject_id),
                        "subject_name": p.subject_name,
                        "marks_obtained": None,
                        "max_marks": p.max_marks,
                        "passing_marks": p.passing_marks,
                        "grade_letter": "PENDING",
                        "entry_status": "PENDING",
                    })
        else:
            st_marks = [m for m in all_marks if str(m.student_id) == str(st.id)]
            for m in st_marks:
                status = (getattr(m, "entry_status", None) or "ENTERED").upper()
                if status == "ENTERED":
                    entered_cnt += 1
                    obt = float(m.marks_obtained or 0.0)
                    mx = float(m.max_marks or 100.0)
                    total_obt += obt
                    total_max += mx
                    if mx > 0 and (obt / mx) * 100.0 < float(ex.passing_percentage or 33.0):
                        failed_any = True
                elif status == "ABSENT":
                    absent_cnt += 1
                elif status == "EXEMPTED":
                    exempted_cnt += 1

        pct = round((total_obt / total_max) * 100.0, 1) if total_max > 0 else None
        if entered_cnt == 0 or pending_cnt > 0:
            res_status = "PENDING"
        elif failed_any:
            res_status = "FAIL"
        else:
            res_status = "PASS"

        results.append({
            "student_id": str(st.id),
            "name": st.name,
            "roll_no": st.roll_no,
            "admission_no": st.admission_no,
            "grade": st.grade,
            "section": st.section,
            "total_obtained": round(total_obt, 1) if entered_cnt > 0 else None,
            "total_max": round(total_max, 1) if total_max > 0 else None,
            "percentage": pct,
            "grade_letter": _calculate_grade(total_obt, total_max) if total_max > 0 else "PENDING",
            "result_status": res_status,
            "entered_count": entered_cnt,
            "absent_count": absent_cnt,
            "exempted_count": exempted_cnt,
            "pending_count": pending_cnt,
            "subjects": subj_breakdown,
        })

    return {
        "exam": _serialize_exam(db, school_id, ex, include_completeness=False),
        "results": results,
    }


@router.get("/parent/child/{student_id}")
def get_parent_child_exams(
    student_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Parent/Student safe exam overview for a child:
    - Shows published datesheets (schedule_published == True)
    - Shows published results (is_published == True)
    - Shows 'Results Pending' for scheduled exams whose results are not yet published.
    """
    school_id = str(user.school_id)
    student = db.query(StudentDB).filter(StudentDB.id == student_id, StudentDB.school_id == school_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    role_lower = (user.role or "").strip().lower()
    if role_lower == "parent":
        link = db.query(ParentStudentDB).filter(
            ParentStudentDB.parent_user_id == user.id,
            ParentStudentDB.student_id == student.id,
        ).first()
        if not link:
            raise HTTPException(status_code=403, detail="Access denied for this student.")

    exams = (
        db.query(Exam)
        .filter(
            Exam.school_id == school_id,
            (Exam.schedule_published == True) | (Exam.is_published == True),
        )
        .order_by(Exam.date.desc())
        .all()
    )

    out = []
    for ex in exams:
        app_grades = ex.get_applicable_grades()
        if app_grades and student.grade not in app_grades and ex.grade not in (student.grade, "All"):
            continue
        papers = (
            db.query(ExamPaperDB)
            .filter(
                ExamPaperDB.school_id == school_id,
                ExamPaperDB.exam_id == ex.id,
                ExamPaperDB.grade == student.grade,
                ExamPaperDB.section == student.section,
            )
            .order_by(ExamPaperDB.exam_date.asc(), ExamPaperDB.start_time.asc())
            .all()
        )
        result_payload = None
        if bool(ex.is_published):
            marks = db.query(Mark).filter(Mark.school_id == school_id, Mark.exam_id == ex.id, Mark.student_id == student.id).all()
            m_map = {str(m.subject_id): m for m in marks}
            tot_obt = 0.0
            tot_max = 0.0
            subj_rows = []
            for p in papers:
                m = m_map.get(str(p.subject_id))
                es = (getattr(m, "entry_status", None) or "ENTERED").upper() if m else "PENDING"
                if es == "ENTERED" and m:
                    tot_obt += float(m.marks_obtained or 0.0)
                    tot_max += float(p.max_marks or m.max_marks or 100.0)
                subj_rows.append({
                    "subject_id": str(p.subject_id),
                    "subject_name": p.subject_name,
                    "subject_code": p.subject_code,
                    "marks_obtained": m.marks_obtained if (m and es == "ENTERED") else None,
                    "max_marks": p.max_marks,
                    "passing_marks": p.passing_marks,
                    "grade_letter": m.grade_letter if (m and es == "ENTERED") else es,
                    "entry_status": es,
                })
            pct = round((tot_obt / tot_max) * 100.0, 1) if tot_max > 0 else None
            result_payload = {
                "published": True,
                "total_obtained": round(tot_obt, 1) if tot_max > 0 else None,
                "total_max": round(tot_max, 1) if tot_max > 0 else None,
                "percentage": pct,
                "subjects": subj_rows,
            }
        else:
            result_payload = {"published": False, "status_label": "Results Pending"}

        out.append({
            "exam_id": str(ex.id),
            "name": ex.name,
            "term": ex.term,
            "academic_year": ex.academic_year,
            "start_date": ex.start_date.isoformat() if ex.start_date else (ex.date.isoformat() if ex.date else None),
            "end_date": ex.end_date.isoformat() if ex.end_date else (ex.date.isoformat() if ex.date else None),
            "schedule_published": bool(ex.schedule_published),
            "is_published": bool(ex.is_published),
            "papers": [_serialize_paper(p) for p in papers],
            "result": result_payload,
        })

    return {
        "student": {"id": str(student.id), "name": student.name, "grade": student.grade, "section": student.section},
        "exams": out,
    }


# ─────────────────────────────────────────
# Phase 6.3: Intelligent Examination Wizard, Duplication & Bulk Ready Approval
# ─────────────────────────────────────────
class WizardResolvePayload(BaseModel):
    academic_year: Optional[str] = None
    applicable_grades: List[str]
    applicable_sections: Optional[List[str]] = None


class WizardSuggestDatesPayload(BaseModel):
    start_date: str
    end_date: str
    subject_ids: List[str]
    applicable_grades: List[str] = []
    applicable_sections: List[str] = []


class WizardSubjectSchedule(BaseModel):
    subject_id: str
    exam_date: str
    start_time: str = "09:00"
    end_time: str = "12:00"
    max_marks: float = 100.0
    passing_marks: Optional[float] = None
    theory_max_marks: Optional[float] = None
    practical_max_marks: Optional[float] = None
    room: Optional[str] = None
    instructions: Optional[str] = None


class WizardClassOverride(BaseModel):
    grade: str
    subject_id: str
    exam_date: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    max_marks: Optional[float] = None
    passing_marks: Optional[float] = None
    theory_max_marks: Optional[float] = None
    practical_max_marks: Optional[float] = None
    instructions: Optional[str] = None


class WizardSectionOverride(BaseModel):
    grade: str
    section: str
    subject_id: str
    exam_date: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    max_marks: Optional[float] = None
    passing_marks: Optional[float] = None
    theory_max_marks: Optional[float] = None
    practical_max_marks: Optional[float] = None
    instructions: Optional[str] = None


class WizardGeneratePayload(BaseModel):
    idempotency_key: Optional[str] = None
    name: str
    exam_code: Optional[str] = None
    term: str = "Term 1"
    academic_year: Optional[str] = None
    exam_type: str = "Term Exam"
    applicable_levels: List[str] = []
    applicable_grades: List[str]
    applicable_sections: List[str] = ["A"]
    start_date: str
    end_date: Optional[str] = None
    total_marks: float = 100.0
    passing_percentage: float = 33.0
    instructions: Optional[str] = None
    publish_schedule: bool = False
    common_schedules: List[WizardSubjectSchedule]
    class_overrides: List[WizardClassOverride] = []
    section_overrides: List[WizardSectionOverride] = []


class DuplicateExamPayload(BaseModel):
    name: str
    exam_code: Optional[str] = None
    term: Optional[str] = None
    academic_year: Optional[str] = None
    start_date: str
    end_date: Optional[str] = None


@router.post("/wizard/resolve-curriculum")
def wizard_resolve_curriculum(
    payload: WizardResolvePayload,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    ay = (payload.academic_year or _get_school_ay(db, school_id)).strip()
    return resolve_curriculum_for_wizard(
        db=db,
        school_id=school_id,
        academic_year=ay,
        selected_grades=payload.applicable_grades,
        selected_sections=payload.applicable_sections or ["A"],
    )


@router.post("/wizard/suggest-dates")
def wizard_suggest_dates(
    payload: WizardSuggestDatesPayload,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)
    start_dt = _parse_date(payload.start_date, "start_date")
    end_dt = _parse_date(payload.end_date, "end_date")
    if end_dt < start_dt:
        raise HTTPException(status_code=400, detail="end_date cannot be earlier than start_date.")
    return suggest_exam_dates(
        db=db,
        school_id=school_id,
        start_dt=start_dt,
        end_dt=end_dt,
        subject_ids=payload.subject_ids,
        grades=payload.applicable_grades,
        sections=payload.applicable_sections,
    )


@router.post("/wizard/generate")
def wizard_generate_exam(
    payload: WizardGeneratePayload,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    """
    Transactionally and idempotently generate parent Examination + all valid
    class/section ExamPaperDB records using authoritative backend curriculum
    resolution and schedule override precedence:
    Exam default -> Common subject -> Class override -> Section override.
    """
    school_id = str(user.school_id)
    if payload.idempotency_key:
        existing = db.query(Exam).filter(
            Exam.school_id == school_id,
            Exam.idempotency_key == payload.idempotency_key.strip(),
        ).first()
        if existing:
            papers = db.query(ExamPaperDB).filter(ExamPaperDB.exam_id == existing.id, ExamPaperDB.school_id == school_id).all()
            return {
                "status": "ok",
                "already_created": True,
                "exam": _serialize_exam(db, school_id, existing),
                "papers": [_enrich_paper(db, school_id, existing, p) for p in papers],
            }

    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Examination name is required.")
    ay = (payload.academic_year or _get_school_ay(db, school_id)).strip()
    start_dt = _parse_date(payload.start_date, "start_date")
    end_dt = _parse_date(payload.end_date, "end_date") if payload.end_date else start_dt
    if end_dt < start_dt:
        raise HTTPException(status_code=400, detail="end_date cannot be earlier than start_date.")

    dup = db.query(Exam).filter(
        Exam.school_id == school_id,
        Exam.academic_year == ay,
        Exam.term == payload.term.strip(),
        func.lower(Exam.name) == name.lower(),
    ).first()
    if dup:
        raise HTTPException(status_code=409, detail=f"Examination '{name}' already exists for {payload.term} ({ay}).")

    # Authoritative backend curriculum resolution
    resolved = resolve_curriculum_for_wizard(
        db=db,
        school_id=school_id,
        academic_year=ay,
        selected_grades=payload.applicable_grades,
        selected_sections=payload.applicable_sections,
    )
    allowed_pairs_by_subj: Dict[str, set] = {}
    for bucket in (
        resolved["common_subjects"],
        resolved["class_specific_subjects"],
        resolved["optional_elective_subjects"],
    ):
        for item in bucket:
            allowed_pairs_by_subj[item["subject_id"]] = {
                (p["grade"], p["section"]) for p in item["applicable_class_sections"]
            }

    class_ov_map = {(ov.grade.strip(), ov.subject_id): ov for ov in payload.class_overrides}
    sec_ov_map = {(ov.grade.strip(), ov.section.strip(), ov.subject_id): ov for ov in payload.section_overrides}

    ex = Exam(
        school_id=school_id,
        name=name,
        exam_code=payload.exam_code,
        term=payload.term.strip(),
        academic_year=ay,
        exam_type=payload.exam_type.strip(),
        grade=resolved["selected_grades"][0] if resolved["selected_grades"] else "All",
        applicable_levels_json=json.dumps(payload.applicable_levels),
        applicable_grades_json=json.dumps(resolved["selected_grades"]),
        applicable_sections_json=json.dumps(resolved["selected_sections"]),
        date=start_dt,
        start_date=start_dt,
        end_date=end_dt,
        total_marks=float(payload.total_marks or 100.0),
        passing_percentage=float(payload.passing_percentage or 33.0),
        instructions=payload.instructions,
        lifecycle_status="SCHEDULE_PUBLISHED" if payload.publish_schedule else "DRAFT",
        schedule_published=bool(payload.publish_schedule),
        schedule_published_at=datetime.now(timezone.utc) if payload.publish_schedule else None,
        is_published=False,
        needs_review=False,
        idempotency_key=payload.idempotency_key.strip() if payload.idempotency_key else None,
    )
    db.add(ex)
    db.flush()

    created_papers: List[ExamPaperDB] = []
    skipped_invalid: List[Dict[str, str]] = []

    for sched in payload.common_schedules:
        valid_pairs = allowed_pairs_by_subj.get(sched.subject_id)
        if not valid_pairs:
            skipped_invalid.append({"subject_id": sched.subject_id, "reason": "Not applicable to any selected class/section"})
            continue

        for g, sec in sorted(valid_pairs):
            c_ov = class_ov_map.get((g, sched.subject_id))
            s_ov = sec_ov_map.get((g, sec, sched.subject_id))

            p_date_str = (s_ov.exam_date if s_ov and s_ov.exam_date else None) or (c_ov.exam_date if c_ov and c_ov.exam_date else None) or sched.exam_date
            p_date = _parse_date(p_date_str, "exam_date")
            st_time = (s_ov.start_time if s_ov and s_ov.start_time else None) or (c_ov.start_time if c_ov and c_ov.start_time else None) or sched.start_time
            en_time = (s_ov.end_time if s_ov and s_ov.end_time else None) or (c_ov.end_time if c_ov and c_ov.end_time else None) or sched.end_time
            mx = (
                s_ov.max_marks if s_ov and s_ov.max_marks is not None else (
                    c_ov.max_marks if c_ov and c_ov.max_marks is not None else (
                        sched.max_marks if sched.max_marks else ex.total_marks
                    )
                )
            )
            pm = (
                s_ov.passing_marks if s_ov and s_ov.passing_marks is not None else (
                    c_ov.passing_marks if c_ov and c_ov.passing_marks is not None else (
                        sched.passing_marks if sched.passing_marks is not None else round(mx * (ex.passing_percentage or 33.0) / 100.0, 2)
                    )
                )
            )
            th_mx = s_ov.theory_max_marks if s_ov and s_ov.theory_max_marks is not None else (c_ov.theory_max_marks if c_ov and c_ov.theory_max_marks is not None else sched.theory_max_marks)
            pr_mx = s_ov.practical_max_marks if s_ov and s_ov.practical_max_marks is not None else (c_ov.practical_max_marks if c_ov and c_ov.practical_max_marks is not None else sched.practical_max_marks)
            instr = (s_ov.instructions if s_ov and s_ov.instructions else None) or (c_ov.instructions if c_ov and c_ov.instructions else None) or sched.instructions

            subj = _validate_paper_inputs(
                db, school_id, ex, g, sec, sched.subject_id,
                p_date, st_time, en_time, float(mx), float(pm), th_mx, pr_mx
            )
            paper = ExamPaperDB(
                school_id=school_id,
                exam_id=ex.id,
                grade=g,
                section=sec,
                subject_id=subj.id,
                exam_date=p_date,
                start_time=st_time,
                end_time=en_time,
                max_marks=float(mx),
                passing_marks=float(pm),
                theory_max_marks=th_mx,
                practical_max_marks=pr_mx,
                room_number=sched.room,
                instructions=instr,
                paper_status="DRAFT",
            )
            db.add(paper)
            db.flush()
            created_papers.append(paper)

    if not created_papers:
        db.rollback()
        raise HTTPException(status_code=400, detail="No valid curriculum subject papers could be generated for the selected classes.")

    # Create synced DatesheetDB
    ds = DatesheetDB(
        school_id=school_id,
        exam_id=ex.id,
        title=f"{ex.name} ({ex.term})",
        grade=resolved["selected_grades"][0] if len(resolved["selected_grades"]) == 1 else "ALL",
        section=resolved["selected_sections"][0] if len(resolved["selected_sections"]) == 1 else "ALL",
        academic_year=ex.academic_year,
        is_published=bool(payload.publish_schedule),
        created_by=user.id,
    )
    db.add(ds)
    db.flush()
    for idx, p in enumerate(created_papers):
        db.add(DatesheetEntryDB(
            datesheet_id=ds.id,
            exam_date=p.exam_date,
            subject_name=p.subject_name,
            subject_code=p.subject_code,
            start_time=p.start_time,
            end_time=p.end_time,
            venue=p.room_number,
            sort_order=idx,
        ))

    db.commit()
    db.refresh(ex)

    if payload.publish_schedule:
        try:
            from services.notification_service import notify_parents_of_student
            grades = {p.grade for p in created_papers}
            st_rows = db.query(StudentDB).filter(StudentDB.school_id == school_id, StudentDB.grade.in_(grades), StudentDB.is_active == True).all()
            for st in st_rows:
                notify_parents_of_student(
                    db=db, student_id=str(st.id), school_id=school_id,
                    title=f"📅 Exam Datesheet Published: {ex.name}",
                    message=f"The examination schedule for {ex.name} ({ex.term}) is now available in your Parent Portal.",
                    event_type="DATESHEET_PUBLISHED",
                    payload={"exam_id": str(ex.id)},
                )
        except Exception:
            pass

    _audit(db, school_id, user, "exam.wizard_generate", "exam", ex.id, {"papers": len(created_papers), "publish_schedule": payload.publish_schedule})
    return {
        "status": "ok",
        "exam": _serialize_exam(db, school_id, ex),
        "papers": [_enrich_paper(db, school_id, ex, p) for p in created_papers],
        "skipped_invalid": skipped_invalid,
    }


@router.post("/{exam_id}/duplicate")
def duplicate_exam(
    exam_id: str,
    payload: DuplicateExamPayload,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    """
    Duplicate an examination configuration into a new DRAFT exam with new dates.
    Revalidates against current curriculum; NEVER copies marks, results, approvals, or publication status.
    """
    school_id = str(user.school_id)
    src = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not src:
        raise HTTPException(status_code=404, detail="Source examination not found")

    new_name = payload.name.strip()
    if not new_name:
        raise HTTPException(status_code=400, detail="New examination name is required.")
    ay = (payload.academic_year or src.academic_year or _get_school_ay(db, school_id)).strip()
    term = (payload.term or src.term or "Term 1").strip()
    start_dt = _parse_date(payload.start_date, "start_date")
    end_dt = _parse_date(payload.end_date, "end_date") if payload.end_date else start_dt
    if end_dt < start_dt:
        raise HTTPException(status_code=400, detail="end_date cannot be earlier than start_date.")

    dup = db.query(Exam).filter(
        Exam.school_id == school_id,
        Exam.academic_year == ay,
        Exam.term == term,
        func.lower(Exam.name) == new_name.lower(),
    ).first()
    if dup:
        raise HTTPException(status_code=409, detail=f"Examination '{new_name}' already exists for {term} ({ay}).")

    src_papers = db.query(ExamPaperDB).filter(ExamPaperDB.exam_id == src.id, ExamPaperDB.school_id == school_id).all()
    grades = src.get_applicable_grades() or ([src.grade] if src.grade else ["10"])
    sections = src.get_applicable_sections() or ["A"]

    resolved = resolve_curriculum_for_wizard(db, school_id, ay, grades, sections)
    current_valid_map: Dict[tuple, Dict[str, Any]] = {}
    for bucket in (resolved["common_subjects"], resolved["class_specific_subjects"], resolved["optional_elective_subjects"]):
        for item in bucket:
            for cs in item["applicable_class_sections"]:
                current_valid_map[(cs["grade"], cs["section"], item["subject_id"])] = item

    new_ex = Exam(
        school_id=school_id,
        name=new_name,
        exam_code=payload.exam_code,
        term=term,
        academic_year=ay,
        exam_type=src.exam_type,
        grade=grades[0] if grades else "All",
        applicable_levels_json=src.applicable_levels_json,
        applicable_grades_json=json.dumps(grades),
        applicable_sections_json=json.dumps(sections),
        date=start_dt,
        start_date=start_dt,
        end_date=end_dt,
        total_marks=src.total_marks,
        passing_percentage=src.passing_percentage,
        instructions=src.instructions,
        lifecycle_status="DRAFT",
        schedule_published=False,
        is_published=False,
        needs_review=False,
    )
    db.add(new_ex)
    db.flush()

    day_span = max(0, (end_dt - start_dt).days)
    src_start = src.start_date or src.date or start_dt
    copied_papers = []
    removed_subjects = []
    copied_keys = set()

    for p in src_papers:
        key = (p.grade, p.section, str(p.subject_id))
        if key not in current_valid_map:
            removed_subjects.append({"grade": p.grade, "section": p.section, "subject_name": p.subject_name})
            continue
        offset = max(0, ((p.exam_date or src_start) - src_start).days)
        new_p_date = start_dt + timedelta(days=min(offset, day_span))
        np = ExamPaperDB(
            school_id=school_id,
            exam_id=new_ex.id,
            grade=p.grade,
            section=p.section,
            subject_id=p.subject_id,
            exam_date=new_p_date,
            start_time=p.start_time,
            end_time=p.end_time,
            max_marks=p.max_marks,
            passing_marks=p.passing_marks,
            theory_max_marks=p.theory_max_marks,
            practical_max_marks=p.practical_max_marks,
            room_number=p.room_number,
            instructions=p.instructions,
            paper_status="DRAFT",
        )
        db.add(np)
        db.flush()
        copied_papers.append(np)
        copied_keys.add(key)

    added_subjects = [
        {"grade": k[0], "section": k[1], "subject_name": v["subject_name"]}
        for k, v in current_valid_map.items()
        if k not in copied_keys
    ]

    db.commit()
    db.refresh(new_ex)
    _audit(db, school_id, user, "exam.duplicate", "exam", new_ex.id, {"source_exam_id": exam_id, "papers": len(copied_papers)})
    return {
        "status": "ok",
        "exam": _serialize_exam(db, school_id, new_ex),
        "papers_count": len(copied_papers),
        "added_subjects": added_subjects,
        "removed_subjects": removed_subjects,
    }


@router.post("/{exam_id}/approve-ready")
def approve_all_ready_papers(
    exam_id: str,
    user=Depends(require_role(["Admin", "Principal", "SuperAdmin"])),
    db: Session = Depends(get_db),
):
    """Bulk-approve ONLY SUBMITTED papers that have zero PENDING student marks."""
    school_id = str(user.school_id)
    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found")

    papers = db.query(ExamPaperDB).filter(ExamPaperDB.school_id == school_id, ExamPaperDB.exam_id == exam_id).all()
    approved_ids = []
    skipped_incomplete = []
    now_dt = datetime.now(timezone.utc)

    for p in papers:
        if (p.paper_status or "").upper() != "SUBMITTED":
            continue
        enriched = _enrich_paper(db, school_id, ex, p)
        if enriched["marks_stats"]["pending_count"] > 0:
            skipped_incomplete.append({"paper_id": str(p.id), "subject_name": p.subject_name, "pending": enriched["marks_stats"]["pending_count"]})
            continue
        p.paper_status = "APPROVED"
        p.return_reason = None
        p.approved_by = user.id
        p.approved_at = now_dt
        db.query(Mark).filter(
            Mark.school_id == school_id,
            Mark.exam_id == exam_id,
            Mark.subject_id == p.subject_id,
        ).update({"review_status": "APPROVED"}, synchronize_session=False)
        approved_ids.append(str(p.id))

    remaining = db.query(ExamPaperDB).filter(
        ExamPaperDB.exam_id == exam_id,
        ExamPaperDB.school_id == school_id,
        ExamPaperDB.paper_status.notin_(["APPROVED", "PUBLISHED"]),
    ).count()
    if remaining == 0 and papers:
        ex.lifecycle_status = "RESULTS_APPROVED"

    db.commit()
    _audit(db, school_id, user, "exam.approve_ready", "exam", exam_id, {"approved_count": len(approved_ids)})
    return {
        "status": "ok",
        "approved_count": len(approved_ids),
        "skipped_incomplete": skipped_incomplete,
        "exam_lifecycle_status": ex.lifecycle_status,
    }
