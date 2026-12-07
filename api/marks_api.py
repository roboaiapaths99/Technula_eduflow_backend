"""
Marks API — Live Gradebook & Marks Matrix for Teachers and School Admin.
Supports class marks retrieval, batch marks upserting, and Gemini AI feedback generation.
SECURED: All school_id values come from JWT user context, never from client.
"""
from __future__ import annotations
from typing import List, Optional, Dict, Any
from datetime import datetime, timezone
from pydantic import BaseModel
from fastapi import APIRouter, HTTPException, Depends, UploadFile, File, Form
from sqlalchemy.orm import Session
from sqlalchemy import func

from db.session import get_db
from models.school import SchoolDB
from models.user_db import UserDB
from models.student_db import StudentDB
from models.exam import Exam
from models.exam_paper_db import ExamPaperDB
from models.subject import Subject
from models.marks import Mark
from models.teacher_feedback import TeacherFeedback
from models.attendance_db import AttendanceDB
from models.audit_log_db import AuditLogDB
from models.teacher_assignment_db import TeacherAssignmentDB
from auth.dependencies import require_role, get_current_user
from services.gemini_service import get_genai_client, settings
from services.risk_engine import run_risk_evaluation
from services.exam_wizard_service import resolve_eligible_students_for_subject
from services.marks_auth_service import (
    assert_active_staff_user,
    get_teacher_assignments_for_marks,
    resolve_class_subject_authorization,
    check_paper_marks_authorization,
)

router = APIRouter(prefix="/marks", tags=["Marks"])

VALID_ENTRY_STATUSES = {"PENDING", "ENTERED", "ABSENT", "EXEMPTED"}


def _calculate_grade(score: float, max_score: float, passing_marks: Optional[float] = None) -> str:
    if max_score <= 0:
        return "N/A"
    if passing_marks is not None and score < passing_marks:
        return "F"
    pct = (score / max_score) * 100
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


class MarkEntry(BaseModel):
    student_id: str
    subject_id: str
    paper_id: Optional[str] = None
    marks_obtained: Optional[float] = None
    theory_marks: Optional[float] = None
    practical_marks: Optional[float] = None
    max_marks: Optional[float] = 100.0
    entry_status: Optional[str] = None
    remarks: Optional[str] = None
    expected_updated_at: Optional[str] = None


class BatchMarksPayload(BaseModel):
    exam_id: str
    marks: List[MarkEntry]


def _get_current_academic_year(db: Session, school_id) -> str:
    sch = db.query(SchoolDB).filter(SchoolDB.id == school_id).first()
    return (sch.academic_year if sch and sch.academic_year else "2025-26").strip()


def _get_teacher_marks_assignments(db: Session, user, academic_year: Optional[str] = None) -> list[TeacherAssignmentDB]:
    return get_teacher_assignments_for_marks(db=db, user=user, academic_year=academic_year)


def _subject_matches_grade(s: Subject, grade: str) -> bool:
    grades = [g.strip().upper() for g in s.get_applicable_grades()]
    if grades:
        return str(grade).strip().upper() in grades
    return True


@router.get("/authorized-scope")
def get_authorized_marks_scope(
    academic_year: Optional[str] = None,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    """Return classes, sections, and subjects the authenticated user is authorized to manage marks for."""
    ay = (academic_year or _get_current_academic_year(db, user.school_id)).strip()
    role_lower = (user.role or "").strip().lower()
    if role_lower in {"admin", "principal", "superadmin"}:
        return {"school_wide": True, "academic_year": ay, "assignments": []}

    assigns = _get_teacher_marks_assignments(db, user, ay)
    subj_ids = {a.subject_id for a in assigns if a.subject_id}
    subj_map = {
        str(s.id): s
        for s in db.query(Subject).filter(Subject.id.in_(subj_ids), Subject.is_active == True).all()
    } if subj_ids else {}

    return {
        "school_wide": False,
        "academic_year": ay,
        "assignments": [
            {
                "id": str(a.id),
                "grade": a.grade,
                "section": a.section,
                "stream": a.stream,
                "role_type": a.role_type,
                "subject_id": str(a.subject_id) if a.subject_id else None,
                "subject_name": subj_map[str(a.subject_id)].name if a.subject_id and str(a.subject_id) in subj_map else None,
                "subject_code": subj_map[str(a.subject_id)].code if a.subject_id and str(a.subject_id) in subj_map else None,
            }
            for a in assigns
        ],
    }


@router.get("/authorized-papers")
def get_authorized_papers(
    exam_id: Optional[str] = None,
    academic_year: Optional[str] = None,
    grade: Optional[str] = None,
    section: Optional[str] = None,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    """Return examination subject papers authorized for the current user."""
    school_id = str(user.school_id)
    role_lower = (user.role or "").strip().lower()
    is_admin = role_lower in {"admin", "principal", "superadmin"}
    ay = (academic_year or _get_current_academic_year(db, school_id)).strip()

    assigns = [] if is_admin else _get_teacher_marks_assignments(db, user, ay)

    exam_q = db.query(Exam).filter(Exam.school_id == school_id)
    if exam_id:
        exam_q = exam_q.filter(Exam.id == exam_id)
    elif ay:
        exam_q = exam_q.filter(Exam.academic_year == ay)
    exams = exam_q.order_by(Exam.date.desc()).all()
    exam_map = {str(e.id): e for e in exams}
    if not exam_map:
        return {"academic_year": ay, "papers": []}

    paper_q = db.query(ExamPaperDB).filter(
        ExamPaperDB.school_id == school_id,
        ExamPaperDB.exam_id.in_(list(exam_map.keys())),
    )
    if grade:
        paper_q = paper_q.filter(ExamPaperDB.grade == grade)
    if section:
        paper_q = paper_q.filter(ExamPaperDB.section == section)
    papers = paper_q.order_by(ExamPaperDB.exam_date.asc(), ExamPaperDB.grade.asc(), ExamPaperDB.section.asc()).all()

    subj_ids = {p.subject_id for p in papers if p.subject_id}
    subj_map = {
        str(s.id): s for s in db.query(Subject).filter(Subject.id.in_(subj_ids)).all()
    } if subj_ids else {}

    out = []
    for p in papers:
        ex = exam_map.get(str(p.exam_id))
        if not is_admin:
            try:
                auth_role = check_paper_marks_authorization(
                    db=db,
                    user=user,
                    grade=p.grade,
                    section=p.section,
                    subject_id=str(p.subject_id),
                    academic_year=ex.academic_year if ex else ay,
                )
            except HTTPException:
                continue
        else:
            auth_role = "Admin"
        sub = subj_map.get(str(p.subject_id))
        total_students = (
            db.query(func.count(StudentDB.id))
            .filter(
                StudentDB.school_id == school_id,
                StudentDB.grade == p.grade,
                StudentDB.section == p.section,
                StudentDB.is_active == True,
            )
            .scalar()
            or 0
        )
        marks_rows = (
            db.query(Mark)
            .filter(
                Mark.school_id == school_id,
                Mark.exam_id == p.exam_id,
                Mark.subject_id == p.subject_id,
                Mark.student_id.in_(
                    db.query(StudentDB.id).filter(
                        StudentDB.school_id == school_id,
                        StudentDB.grade == p.grade,
                        StudentDB.section == p.section,
                        StudentDB.is_active == True,
                    )
                ),
            )
            .all()
        )
        entered_cnt = sum(1 for m in marks_rows if (m.entry_status or "ENTERED").upper() == "ENTERED")
        absent_cnt = sum(1 for m in marks_rows if (m.entry_status or "").upper() == "ABSENT")
        exempted_cnt = sum(1 for m in marks_rows if (m.entry_status or "").upper() == "EXEMPTED")
        pending_cnt = max(0, total_students - entered_cnt - absent_cnt - exempted_cnt)

        out.append({
            "id": str(p.id),
            "exam_id": str(p.exam_id),
            "exam_name": ex.name if ex else "",
            "term": ex.term if ex else "",
            "academic_year": ex.academic_year if ex else ay,
            "lifecycle_status": ex.lifecycle_status if ex else "DRAFT",
            "grade": p.grade,
            "section": p.section,
            "subject_id": str(p.subject_id),
            "subject_name": p.subject_name or (sub.name if sub else ""),
            "subject_code": p.subject_code or (sub.code if sub else ""),
            "exam_date": p.exam_date.isoformat() if p.exam_date else None,
            "start_time": p.start_time,
            "end_time": p.end_time,
            "max_marks": p.max_marks,
            "passing_marks": p.passing_marks,
            "theory_max_marks": p.theory_max_marks,
            "practical_max_marks": p.practical_max_marks,
            "paper_status": p.paper_status,
            "return_reason": p.return_reason,
            "authorization_role": auth_role,
            "total_students": total_students,
            "entered_count": entered_cnt,
            "absent_count": absent_cnt,
            "exempted_count": exempted_cnt,
            "pending_count": pending_cnt,
        })

    return {"academic_year": ay, "papers": out}


@router.get("/matrix")
def get_marks_matrix(
    exam_id: str,
    grade: str = "10",
    section: str = "A",
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    """
    Returns subjects (from ExamPaperDB if configured, else curriculum), students,
    and marks matrix for a class and exam. Missing marks are explicitly PENDING (None),
    never defaulted to 0.0 / F.
    """
    school_id = str(user.school_id)
    exam_obj = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not exam_obj:
        raise HTTPException(status_code=404, detail="Examination not found in your school")

    grade_clean = str(grade or "").strip()
    section_clean = str(section or "").strip().upper()

    is_admin, allowed_subject_ids, auth_role = resolve_class_subject_authorization(
        db=db,
        user=user,
        grade=grade_clean,
        section=section_clean,
        academic_year=exam_obj.academic_year,
    )

    # 1. Prefer configured ExamPaperDB records for this exam/class/section
    papers = (
        db.query(ExamPaperDB)
        .filter(
            ExamPaperDB.school_id == school_id,
            ExamPaperDB.exam_id == exam_id,
            func.upper(func.trim(ExamPaperDB.grade)) == grade_clean.upper(),
            func.upper(func.trim(ExamPaperDB.section)) == section_clean,
        )
        .order_by(ExamPaperDB.exam_date.asc(), ExamPaperDB.start_time.asc())
        .all()
    )

    if papers:
        sub_list = [
            {
                "id": str(p.subject_id),
                "paper_id": str(p.id),
                "name": p.subject_name,
                "code": p.subject_code,
                "max_marks": p.max_marks,
                "passing_marks": p.passing_marks,
                "theory_max_marks": p.theory_max_marks,
                "practical_max_marks": p.practical_max_marks,
                "paper_status": p.paper_status,
                "return_reason": p.return_reason,
                "exam_date": p.exam_date.isoformat() if p.exam_date else None,
                "start_time": p.start_time,
                "end_time": p.end_time,
            }
            for p in papers
            if (allowed_subject_ids is None or str(p.subject_id) in allowed_subject_ids)
        ]
    else:
        subjects = (
            db.query(Subject)
            .filter(Subject.school_id == school_id, Subject.is_active == True)
            .order_by(Subject.sort_order.asc(), Subject.name.asc())
            .all()
        )
        default_max = float(exam_obj.total_marks or 100.0)
        default_pass = round(default_max * float(exam_obj.passing_percentage or 33.0) / 100.0, 2)
        sub_list = [
            {
                "id": str(s.id),
                "paper_id": None,
                "name": s.name,
                "code": s.code,
                "max_marks": default_max,
                "passing_marks": default_pass,
                "theory_max_marks": None,
                "practical_max_marks": None,
                "paper_status": "MARKS_ENTRY_OPEN",
                "return_reason": None,
                "exam_date": None,
                "start_time": None,
                "end_time": None,
            }
            for s in subjects
            if _subject_matches_grade(s, grade)
            and (allowed_subject_ids is None or str(s.id) in allowed_subject_ids)
        ]

    # 2. Get students in grade/section
    students = (
        db.query(StudentDB)
        .filter(
            StudentDB.school_id == school_id,
            func.upper(func.trim(StudentDB.grade)) == grade_clean.upper(),
            func.upper(func.trim(StudentDB.section)) == section_clean,
            StudentDB.is_active == True,
        )
        .order_by(StudentDB.roll_no.asc(), StudentDB.name.asc())
        .all()
    )

    # 3. Get existing marks for this exam
    st_ids = [s.id for s in students]
    existing_marks = (
        db.query(Mark)
        .filter(
            Mark.school_id == school_id,
            Mark.exam_id == exam_id,
            Mark.student_id.in_(st_ids),
        )
        .all()
    ) if st_ids else []

    uploader_ids = {m.uploaded_by for m in existing_marks if m.uploaded_by}
    uploader_map = {
        str(u.id): (u.full_name or u.email)
        for u in db.query(UserDB).filter(UserDB.id.in_(uploader_ids)).all()
    } if uploader_ids else {}

    marks_map: Dict[str, Dict[str, Any]] = {}
    for m in existing_marks:
        sid = str(m.student_id)
        sub_id = str(m.subject_id)
        if sid not in marks_map:
            marks_map[sid] = {}
        status = (getattr(m, "entry_status", None) or "ENTERED").upper()
        obt = m.marks_obtained if status == "ENTERED" else None
        upd_at = m.updated_at or m.created_at
        marks_map[sid][sub_id] = {
            "obtained": obt,
            "marks_obtained": obt,
            "theory_marks": m.theory_marks if status == "ENTERED" else None,
            "practical_marks": m.practical_marks if status == "ENTERED" else None,
            "max": m.max_marks,
            "max_marks": m.max_marks,
            "grade": m.grade_letter if status == "ENTERED" else status,
            "entry_status": status,
            "review_status": getattr(m, "review_status", "DRAFT") or "DRAFT",
            "remarks": getattr(m, "remarks", None),
            "paper_id": str(m.paper_id) if getattr(m, "paper_id", None) else None,
            "updated_at": upd_at.isoformat() if upd_at else None,
            "updated_by_name": uploader_map.get(str(m.uploaded_by)) if m.uploaded_by else None,
        }

    # Resolve per-subject eligible students (for electives & streams)
    subj_obj_map = {
        str(s.id): s
        for s in db.query(Subject).filter(Subject.school_id == school_id, Subject.id.in_([sub["id"] for sub in sub_list])).all()
    } if sub_list else {}
    eligible_by_subj = {
        sub["id"]: {str(s.id) for s in resolve_eligible_students_for_subject(db, school_id, grade, section, subj_obj_map.get(sub["id"]))}
        for sub in sub_list
    }

    # Format student rows (missing marks are explicitly PENDING, never 0.0 / F)
    rows = []
    for st in students:
        sid = str(st.id)
        # If all visible subjects are inapplicable to this student (e.g. Teacher viewing single optional/stream subject), omit student from roster
        if sub_list and all(sid not in eligible_by_subj.get(sub["id"], set()) for sub in sub_list):
            continue
        st_marks = marks_map.get(sid, {})
        row_marks = {}
        for sub in sub_list:
            if sid not in eligible_by_subj.get(sub["id"], set()):
                row_marks[sub["id"]] = {
                    "obtained": None,
                    "marks_obtained": None,
                    "theory_marks": None,
                    "practical_marks": None,
                    "max": sub["max_marks"],
                    "max_marks": sub["max_marks"],
                    "grade": "N/A",
                    "entry_status": "NOT_APPLICABLE",
                    "review_status": "N/A",
                    "remarks": None,
                    "paper_id": sub.get("paper_id"),
                }
                continue
            row_marks[sub["id"]] = st_marks.get(
                sub["id"],
                {
                    "obtained": None,
                    "marks_obtained": None,
                    "theory_marks": None,
                    "practical_marks": None,
                    "max": sub["max_marks"],
                    "max_marks": sub["max_marks"],
                    "grade": "PENDING",
                    "entry_status": "PENDING",
                    "review_status": "DRAFT",
                    "remarks": None,
                    "paper_id": sub.get("paper_id"),
                },
            )
        rows.append({
            "student_id": sid,
            "name": st.name,
            "roll_no": st.roll_no,
            "admission_no": st.admission_no,
            "marks": row_marks,
        })

    return {
        "school_id": school_id,
        "exam_id": exam_id,
        "exam_name": exam_obj.name,
        "lifecycle_status": exam_obj.lifecycle_status,
        "is_published": bool(exam_obj.is_published),
        "authorization_role": auth_role,
        "grade": grade,
        "section": section,
        "subjects": sub_list,
        "roster": rows,
    }


@router.post("/batch")
def save_batch_marks(
    payload: BatchMarksPayload,
    db: Session = Depends(get_db),
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
):
    """
    Upsert draft marks for multiple students across subjects.
    Supports explicit entry_status: PENDING | ENTERED | ABSENT | EXEMPTED.
    Does NOT publish results or notify parents (publication is an explicit Admin workflow).
    """
    school_id = str(user.school_id)  # SECURE: from JWT
    exam_id = payload.exam_id
    exam_obj = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not exam_obj:
        raise HTTPException(status_code=404, detail="Examination not found in your school")

    if (exam_obj.lifecycle_status or "").upper() in {"RESULTS_APPROVED", "RESULTS_PUBLISHED", "ARCHIVED"} or exam_obj.is_published:
        raise HTTPException(
            status_code=400,
            detail="Marks cannot be edited after results are approved or published. Reopen results first.",
        )

    db_user = assert_active_staff_user(db, user)
    role_lower = (db_user.role or "").strip().lower()
    is_admin = role_lower in {"admin", "principal", "superadmin"}

    # Phase 1: Pre-validate EVERY entry before writing any DB changes (no partial unauthorized writes!)
    prepared = []
    for entry in payload.marks:
        student_check = db.query(StudentDB).filter(
            StudentDB.id == entry.student_id,
            StudentDB.school_id == school_id,
        ).first()
        if not student_check:
            raise HTTPException(status_code=404, detail=f"Student '{entry.student_id}' not found in your school.")

        auth_role = check_paper_marks_authorization(
            db=db,
            user=db_user,
            grade=student_check.grade,
            section=student_check.section,
            subject_id=str(entry.subject_id),
            academic_year=exam_obj.academic_year,
        )

        # Resolve ExamPaperDB if present
        paper = None
        if entry.paper_id:
            paper = db.query(ExamPaperDB).filter(
                ExamPaperDB.id == entry.paper_id,
                ExamPaperDB.school_id == school_id,
                ExamPaperDB.exam_id == exam_id,
            ).first()
        if not paper:
            paper = db.query(ExamPaperDB).filter(
                ExamPaperDB.school_id == school_id,
                ExamPaperDB.exam_id == exam_id,
                ExamPaperDB.grade == student_check.grade,
                ExamPaperDB.section == student_check.section,
                ExamPaperDB.subject_id == entry.subject_id,
            ).first()

        if paper:
            p_status = (paper.paper_status or "DRAFT").upper()
            if p_status in {"APPROVED", "PUBLISHED"}:
                raise HTTPException(
                    status_code=400,
                    detail=f"Paper '{paper.subject_name}' is {p_status} and locked for editing.",
                )

        if entry.entry_status:
            status = entry.entry_status.strip().upper()
            if status not in VALID_ENTRY_STATUSES:
                raise HTTPException(status_code=400, detail=f"Invalid entry_status '{entry.entry_status}'")
        elif entry.marks_obtained is None and entry.theory_marks is None and entry.practical_marks is None:
            status = "PENDING"
        else:
            status = "ENTERED"

        max_m = (
            float(paper.max_marks)
            if paper and paper.max_marks and paper.max_marks > 0
            else (float(entry.max_marks) if entry.max_marks and entry.max_marks > 0 else float(exam_obj.total_marks or 100.0))
        )
        passing_m = float(paper.passing_marks) if paper and paper.passing_marks is not None else None

        theory_val = entry.theory_marks
        practical_val = entry.practical_marks
        marks_val = entry.marks_obtained

        if status == "ENTERED":
            if marks_val is None and (theory_val is not None or practical_val is not None):
                marks_val = float(theory_val or 0.0) + float(practical_val or 0.0)
            if marks_val is None:
                raise HTTPException(status_code=400, detail="marks_obtained is required when entry_status is ENTERED")
            if marks_val < 0 or marks_val > max_m:
                raise HTTPException(
                    status_code=400,
                    detail=f"Marks ({marks_val}) must be between 0 and max_marks ({max_m}).",
                )
            if theory_val is not None:
                if theory_val < 0 or (paper and paper.theory_max_marks is not None and theory_val > paper.theory_max_marks):
                    raise HTTPException(status_code=400, detail="Theory marks out of allowed range.")
            if practical_val is not None:
                if practical_val < 0 or (paper and paper.practical_max_marks is not None and practical_val > paper.practical_max_marks):
                    raise HTTPException(status_code=400, detail="Practical marks out of allowed range.")
            db_marks = float(marks_val)
            grade_letter = _calculate_grade(db_marks, max_m, passing_m)
        else:
            db_marks = 0.0
            theory_val = None
            practical_val = None
            grade_letter = status

        rec = db.query(Mark).filter(
            Mark.school_id == school_id,
            Mark.exam_id == exam_id,
            Mark.student_id == entry.student_id,
            Mark.subject_id == entry.subject_id,
        ).first()

        # Optimistic concurrency check
        if rec and entry.expected_updated_at:
            cur_ts = (rec.updated_at or rec.created_at)
            if cur_ts and cur_ts.isoformat() != entry.expected_updated_at:
                raise HTTPException(
                    status_code=409,
                    detail=f"Marks for {student_check.name} were updated by another authorized user since you loaded this sheet. Please refresh and retry.",
                )

        prepared.append((entry, student_check, paper, rec, status, db_marks, theory_val, practical_val, max_m, grade_letter, auth_role))

    # Phase 2: Apply validated writes & audit trail atomically
    now_utc = datetime.now(timezone.utc)
    count = 0
    audit_changes = []
    for entry, student_check, paper, rec, status, db_marks, theory_val, practical_val, max_m, grade_letter, auth_role in prepared:
        prev_status = (getattr(rec, "entry_status", None) or "PENDING") if rec else "PENDING"
        prev_marks = rec.marks_obtained if (rec and prev_status == "ENTERED") else None
        if rec:
            rec.paper_id = paper.id if paper else rec.paper_id
            rec.marks_obtained = db_marks
            rec.theory_marks = theory_val
            rec.practical_marks = practical_val
            rec.max_marks = max_m
            rec.grade_letter = grade_letter
            rec.entry_status = status
            rec.review_status = "DRAFT"
            rec.remarks = entry.remarks
            rec.uploaded_by = db_user.id
            rec.updated_at = now_utc
        else:
            rec = Mark(
                school_id=school_id,
                student_id=entry.student_id,
                exam_id=exam_id,
                paper_id=paper.id if paper else None,
                subject_id=entry.subject_id,
                marks_obtained=db_marks,
                theory_marks=theory_val,
                practical_marks=practical_val,
                max_marks=max_m,
                grade_letter=grade_letter,
                entry_status=status,
                review_status="DRAFT",
                remarks=entry.remarks,
                uploaded_by=db_user.id,
                updated_at=now_utc,
            )
            db.add(rec)
        audit_changes.append({
            "student_id": str(entry.student_id),
            "paper_id": str(paper.id) if paper else None,
            "subject_id": str(entry.subject_id),
            "previous_status": prev_status,
            "previous_marks": prev_marks,
            "updated_status": status,
            "updated_marks": db_marks if status == "ENTERED" else None,
            "authorization_role": auth_role,
        })
        count += 1

    db.commit()

    # Record audit log
    try:
        audit = AuditLogDB(
            school_id=school_id,
            user_id=db_user.id,
            user_email=getattr(db_user, "email", None),
            action="marks.batch_upsert",
            resource_type="marks",
            resource_id=exam_id,
            details={
                "exam_id": exam_id,
                "records_count": count,
                "teacher_name": db_user.full_name,
                "updated_at": now_utc.isoformat(),
                "changes": audit_changes[:50],
            },
        )
        db.add(audit)
        db.commit()
    except Exception:
        pass

    # Notify Admins, Class Teachers & Subject Teachers whenever anyone enters/updates marks
    if count > 0:
        try:
            import logging
            from services.notification_service import create_in_app_notification

            grouped_counts: Dict[tuple, set] = {}
            for entry, student_check, paper, _rec, status, db_marks, _th, _pr, _mx, _gl, _ar in prepared:
                if status == "PENDING":
                    continue
                key = (
                    str(student_check.grade or "").strip(),
                    str(student_check.section or "").strip().upper(),
                    str(entry.subject_id),
                )
                grouped_counts.setdefault(key, set()).add(str(entry.student_id))

            if grouped_counts:
                subj_ids_notify = list({k[2] for k in grouped_counts.keys()})
                subj_name_map = {
                    str(s.id): s.name
                    for s in db.query(Subject).filter(Subject.id.in_(subj_ids_notify)).all()
                }
                actor_display = db_user.full_name or db_user.email or "Staff"

                admin_ids = {
                    str(u.id)
                    for u in db.query(UserDB).filter(
                        UserDB.school_id == school_id,
                        UserDB.is_active == True,
                        UserDB.deleted_at.is_(None),
                        func.lower(UserDB.role).in_(["admin", "principal"]),
                    ).all()
                }

                for (g, sec, sub_id), stu_set in grouped_counts.items():
                    sub_name = subj_name_map.get(sub_id, "Subject")
                    stu_cnt = len(stu_set)

                    ct_rows = db.query(TeacherAssignmentDB).filter(
                        TeacherAssignmentDB.school_id == school_id,
                        TeacherAssignmentDB.academic_year == exam_obj.academic_year,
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
                    ct_ids = {str(ta.teacher_user_id) for ta in ct_rows}

                    st_rows = db.query(TeacherAssignmentDB).filter(
                        TeacherAssignmentDB.school_id == school_id,
                        TeacherAssignmentDB.academic_year == exam_obj.academic_year,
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
                    st_ids = {str(ta.teacher_user_id) for ta in st_rows}

                    recipients = (admin_ids | ct_ids | st_ids) - {str(db_user.id)}
                    title = f"Marks Updated: {sub_name} (Class {g}-{sec})"
                    msg = f'{actor_display} entered/updated {sub_name} marks for {stu_cnt} student(s) in Class {g}-{sec} ({exam_obj.name}).'
                    for rid in recipients:
                        create_in_app_notification(
                            db=db,
                            school_id=school_id,
                            user_id=rid,
                            title=title,
                            message=msg,
                            event_type="MARKS_ENTERED",
                            payload={"exam_id": str(exam_id), "grade": g, "section": sec, "subject_id": sub_id, "student_count": stu_cnt},
                        )

            # Notify parents when a student fails a subject & auto-evaluate Risk Center
            from models.parent_student_db import ParentStudentDB
            from services.notification_service import dispatch_multi_channel_notification
            from services.risk_engine import run_risk_evaluation

            pass_pct_default = float(exam_obj.passing_percentage or 33.0)
            failed_by_student: Dict[str, tuple] = {}
            affected_student_ids = set()
            for entry, student_check, paper, _rec, status, db_marks, _th, _pr, max_m, grade_letter, _ar in prepared:
                if status == "PENDING":
                    continue
                affected_student_ids.add(str(student_check.id))
                if status == "ABSENT" or db_marks is None or not max_m or max_m <= 0:
                    continue
                pm = float(paper.passing_marks) if (paper and paper.passing_marks is not None) else None
                pct_val = (float(db_marks) / float(max_m)) * 100.0
                is_failed = (pm is not None and float(db_marks) < pm) or grade_letter == "F" or pct_val < pass_pct_default
                if is_failed:
                    s_name = subj_name_map.get(str(entry.subject_id), "Subject") if grouped_counts else "Subject"
                    info = failed_by_student.setdefault(str(student_check.id), (student_check, []))
                    info[1].append(f"{s_name} ({round(float(db_marks), 1)}/{round(float(max_m), 1)})")

            for st_id_str, (st_obj, fail_list) in failed_by_student.items():
                parents = (
                    db.query(UserDB)
                    .join(ParentStudentDB, ParentStudentDB.parent_user_id == UserDB.id)
                    .filter(
                        ParentStudentDB.student_id == st_obj.id,
                        ParentStudentDB.is_verified == True,
                    )
                    .all()
                )
                seen_p = set()
                for p in parents:
                    if p.id in seen_p:
                        continue
                    seen_p.add(p.id)
                    dispatch_multi_channel_notification(
                        db=db,
                        school_id=str(school_id),
                        user_id=p.id,
                        title=f"⚠️ Subject Attention Required: {st_obj.name}",
                        message=f"{st_obj.name} scored below passing marks in {', '.join(fail_list)} ({exam_obj.name}). Immediate attention is required.",
                        event_type="MARKS_FAIL_ALERT",
                        phone=p.phone,
                        email=p.email,
                        payload={
                            "exam_id": str(exam_id),
                            "student_id": st_id_str,
                            "screen": "report",
                            "type": "MARKS_FAIL_ALERT",
                        },
                    )

            for st_id_str in affected_student_ids:
                try:
                    run_risk_evaluation(db, school_id=school_id, student_id=st_id_str)
                except Exception:
                    pass
        except Exception as notif_err:
            logging.getLogger(__name__).warning(f"Failed to dispatch marks entered notifications: {notif_err}")

    return {"status": "ok", "saved_count": count, "updated_at": now_utc.isoformat(), "updated_by_name": db_user.full_name}


@router.put("/batch", summary="Update marks batch for class")
def update_batch_marks(
    payload: BatchMarksPayload,
    db: Session = Depends(get_db),
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
):
    """Update marks batch with recalculation and audit logging."""
    return save_batch_marks(payload, db, user)


# ─────────────────────────────────────────
# AI Feedback Synthesizer for Teacher PWA
# ─────────────────────────────────────────
class GenerateFeedbackRequest(BaseModel):
    student_id: str
    exam_id: str


@router.post("/ai-generate-feedback")
def generate_ai_feedback(
    payload: GenerateFeedbackRequest,
    db: Session = Depends(get_db),
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
):
    """
    Fetches real marks and attendance for the student,
    and uses Gemini (or intelligent rule-based engine) to generate:
    - strengths
    - needs_work
    - feedback (narrative remarks)
    """
    school_id = str(user.school_id)

    student = db.query(StudentDB).filter(
        StudentDB.id == payload.student_id,
        StudentDB.school_id == school_id,
    ).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    exam = db.query(Exam).filter(Exam.id == payload.exam_id).first()

    # 1. Fetch marks
    marks = (
        db.query(Mark, Subject)
        .join(Subject, Mark.subject_id == Subject.id)
        .filter(Mark.student_id == payload.student_id, Mark.exam_id == payload.exam_id)
        .all()
    )

    marks_summary = []
    total_obtained = 0.0
    total_max = 0.0
    for m, s in marks:
        pct = (m.marks_obtained / m.max_marks * 100) if m.max_marks > 0 else 0
        marks_summary.append(f"{s.name}: {m.marks_obtained}/{m.max_marks} ({pct:.1f}%)")
        total_obtained += m.marks_obtained
        total_max += m.max_marks

    overall_pct = (total_obtained / total_max * 100) if total_max > 0 else 75.0

    # 2. Fetch attendance
    total_att = db.query(AttendanceDB).filter(AttendanceDB.student_id == payload.student_id).count()
    present_att = db.query(AttendanceDB).filter(AttendanceDB.student_id == payload.student_id, AttendanceDB.status == "Present").count()
    att_pct = (present_att / total_att * 100) if total_att > 0 else 90.0

    # 3. Gemini Generation
    strengths = ""
    needs_work = ""
    narrative = ""

    prompt = f"""You are a caring, perceptive academic teacher writing formal term evaluation remarks for a student report card.
Student Name: {student.name}
Class: Grade {student.grade}-{student.section}
Exam: {exam.name if exam else 'Term Examination'}
Overall Percentage: {overall_pct:.1f}%
Attendance: {att_pct:.1f}%
Subject Breakdown: {', '.join(marks_summary) if marks_summary else 'Average 80% across core subjects'}

Generate a JSON response with exactly three keys:
1. "strengths": A comma-separated list of 2-3 key cognitive or behavioral strengths (e.g. "Analytical Thinking, Consistent Class Participation").
2. "needs_work": A comma-separated list of 2-3 actionable improvement areas (e.g. "Speed in descriptive writing, Algebra practice").
3. "feedback": A warm, constructive 2-3 sentence personalized teacher narrative remark for the parent and student.

Output ONLY valid JSON."""

    try:
        client = get_genai_client()
        if client and settings.GEMINI_API_KEY:
            resp = client.generate_content(
                prompt,
                generation_config={
                    "temperature": 0.4,
                    "max_output_tokens": 600,
                    "response_mime_type": "application/json",
                },
            )
            text_resp = resp.text.strip()
            # Clean markdown json code blocks if present
            if text_resp.startswith("```"):
                text_resp = text_resp.split("```")[1]
                if text_resp.startswith("json"):
                    text_resp = text_resp[4:]
            import json
            data = json.loads(text_resp.strip())
            strengths = data.get("strengths", "")
            needs_work = data.get("needs_work", "")
            narrative = data.get("feedback", "")
    except Exception as e:
        print(f"[AI Feedback Error]: {e}")

    # Fallback if Gemini not available or failed
    if not narrative:
        if overall_pct >= 85:
            strengths = "High Conceptual Clarity, Excellent Problem Solving, Active Class Leadership"
            needs_work = "Timed practice for competitive edge, advanced problem solving"
            narrative = f"{student.name} demonstrates exceptional grasp across subjects with an impressive {overall_pct:.1f}% average. With continued dedication and curiosity, {student.name} is well-positioned for top academic honors."
        elif overall_pct >= 70:
            strengths = "Good Classroom Engagement, Consistent Homework Submissions"
            needs_work = f"Targeted revision in weaker subject areas, regular mock tests"
            narrative = f"{student.name} has maintained steady academic progress this term with a respectable {overall_pct:.1f}% standing. Focusing on regular practice in challenging areas will unlock {student.name}'s true potential."
        else:
            strengths = "Curiosity in practical activities, Willingness to ask questions"
            needs_work = "Consistency in daily study schedule, attendance regularity"
            narrative = f"{student.name} has genuine potential but needs greater consistency in study routines and concept reinforcement. We recommend structured daily revision and closer teacher mentoring."

    return {
        "status": "ok",
        "student_id": payload.student_id,
        "student_name": student.name,
        "overall_percentage": round(overall_pct, 1),
        "attendance_percentage": round(att_pct, 1),
        "strengths": strengths,
        "needs_work": needs_work,
        "feedback": narrative,
    }


# ─────────────────────────────────────────
# Save / Retrieve Feedback
# ─────────────────────────────────────────
class SaveFeedbackPayload(BaseModel):
    student_id: str
    exam_id: str
    feedback: str
    strengths: Optional[str] = None
    needs_work: Optional[str] = None


@router.post("/feedback")
def save_feedback(
    payload: SaveFeedbackPayload,
    db: Session = Depends(get_db),
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
):
    """Save or update teacher feedback for a student and exam."""
    school_id = str(user.school_id)

    # Verify student belongs to this school
    student_check = db.query(StudentDB).filter(
        StudentDB.id == payload.student_id,
        StudentDB.school_id == school_id,
    ).first()
    if not student_check:
        raise HTTPException(status_code=404, detail="Student not found")

    rec = db.query(TeacherFeedback).filter(
        TeacherFeedback.student_id == payload.student_id,
        TeacherFeedback.exam_id == payload.exam_id,
    ).first()

    if rec:
        rec.feedback = payload.feedback.strip()
        rec.strengths = (payload.strengths or "").strip() or None
        rec.needs_work = (payload.needs_work or "").strip() or None
        rec.teacher_id = user.id
    else:
        rec = TeacherFeedback(
            school_id=school_id,
            student_id=payload.student_id,
            exam_id=payload.exam_id,
            teacher_id=user.id,
            feedback=payload.feedback.strip(),
            strengths=(payload.strengths or "").strip() or None,
            needs_work=(payload.needs_work or "").strip() or None,
        )
        db.add(rec)

    db.commit()
    return {"status": "ok", "message": "Teacher evaluation remarks saved successfully"}


@router.get("/feedback/{student_id}/{exam_id}")
def get_feedback(
    student_id: str,
    exam_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve saved feedback for a student and exam."""
    # Verify student belongs to user's school & parent ownership
    role_lower = (user.role or "").strip().lower()
    if role_lower != "superadmin":
        student_check = db.query(StudentDB).filter(
            StudentDB.id == student_id,
            StudentDB.school_id == user.school_id,
        ).first()
        if not student_check:
            raise HTTPException(status_code=404, detail="Student not found")
        if role_lower in {"parent", "student"}:
            from models.parent_student_db import ParentStudentDB
            from models.exam import Exam
            if role_lower == "parent":
                linked = db.query(ParentStudentDB).filter(
                    ParentStudentDB.parent_user_id == user.id,
                    ParentStudentDB.student_id == student_id,
                    ParentStudentDB.is_verified == True,
                    ParentStudentDB.status == "approved",
                ).first()
                if not linked:
                    raise HTTPException(status_code=403, detail="Access denied for this student")
            ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == user.school_id).first()
            if ex and not bool(ex.is_published):
                raise HTTPException(status_code=403, detail="Exam results are not yet published")

    rec = db.query(TeacherFeedback).filter(
        TeacherFeedback.student_id == student_id,
        TeacherFeedback.exam_id == exam_id,
    ).first()

    if not rec:
        return {"exists": False, "feedback": "", "strengths": "", "needs_work": ""}

    return {
        "exists": True,
        "feedback": rec.feedback,
        "strengths": rec.strengths or "",
        "needs_work": rec.needs_work or "",
        "created_at": rec.created_at.isoformat() if rec.created_at else None,
    }


@router.post("/import")
async def import_marks_sheet(
    exam_id: str = Form(...),
    grade: str = Form(...),
    section: str = Form(...),
    subject_id: Optional[str] = Form(None),
    file: UploadFile = File(...),
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    """
    Import student marks from a CSV or Excel (.xlsx) file for a class-section.
    Columns supported:
      - Student match: admission_no | roll_no | student_name / name
      - Subject match (if subject_id not passed): subject_code | subject_name | subject_id
      - Score: marks | marks_obtained | score (supports numbers, AB/ABSENT, EX/EXEMPT/EXEMPTED, or blank=PENDING)
      - Optional: remarks
    """
    import csv
    import io

    school_id = str(user.school_id)
    grade_clean = str(grade or "").strip()
    section_clean = str(section or "").strip().upper()

    ex = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == school_id).first()
    if not ex:
        raise HTTPException(status_code=404, detail="Examination not found in your school")

    raw_bytes = await file.read()
    filename = (file.filename or "").lower()
    rows: List[Dict[str, Any]] = []

    if filename.endswith(".xlsx") or filename.endswith(".xls"):
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)
            ws = wb.active
            raw_rows = list(ws.iter_rows(values_only=True))
            if not raw_rows:
                raise HTTPException(status_code=400, detail="Uploaded Excel file is empty")
            headers = [str(h or "").strip().lower().replace(" ", "_") for h in raw_rows[0]]
            for r in raw_rows[1:]:
                if not any(v is not None and str(v).strip() != "" for v in r):
                    continue
                rows.append({headers[i]: (r[i] if i < len(r) else None) for i in range(len(headers))})
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Failed to parse Excel file: {e}")
    else:
        try:
            text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw_bytes.decode("latin-1")
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            raise HTTPException(status_code=400, detail="Uploaded CSV file has no header row")
        for r in reader:
            norm = {str(k or "").strip().lower().replace(" ", "_"): v for k, v in r.items()}
            if any(v is not None and str(v).strip() != "" for v in norm.values()):
                rows.append(norm)

    if not rows:
        raise HTTPException(status_code=400, detail="No data rows found in uploaded file")

    students = (
        db.query(StudentDB)
        .filter(
            StudentDB.school_id == school_id,
            func.upper(func.trim(StudentDB.grade)) == grade_clean.upper(),
            func.upper(func.trim(StudentDB.section)) == section_clean,
            StudentDB.is_active == True,
        )
        .all()
    )
    by_adm = {str(s.admission_no or "").strip().lower(): s for s in students if s.admission_no}
    by_roll = {str(s.roll_no or "").strip().lower(): s for s in students if s.roll_no is not None}
    by_name = {str(s.name or "").strip().lower(): s for s in students if s.name}

    papers = (
        db.query(ExamPaperDB)
        .filter(
            ExamPaperDB.school_id == school_id,
            ExamPaperDB.exam_id == exam_id,
            func.upper(func.trim(ExamPaperDB.grade)) == grade_clean.upper(),
            func.upper(func.trim(ExamPaperDB.section)) == section_clean,
        )
        .all()
    )
    paper_by_subj = {str(p.subject_id): p for p in papers}

    subjects = db.query(Subject).filter(Subject.school_id == school_id, Subject.is_active == True).all()
    subj_by_id = {str(s.id): s for s in subjects}
    subj_by_code = {str(s.code or "").strip().lower(): s for s in subjects if s.code}
    subj_by_name = {str(s.name or "").strip().lower(): s for s in subjects if s.name}

    entries: List[MarkEntry] = []
    skipped_rows: List[str] = []

    for idx, row in enumerate(rows, start=2):
        adm_val = str(row.get("admission_no") or row.get("adm_no") or "").strip().lower()
        roll_val = str(row.get("roll_no") or row.get("roll") or "").strip().lower()
        name_val = str(row.get("student_name") or row.get("name") or "").strip().lower()

        stu = by_adm.get(adm_val) or by_roll.get(roll_val) or by_name.get(name_val)
        if not stu:
            skipped_rows.append(f"Row {idx}: student not found")
            continue

        row_subj_id = (subject_id or "").strip() or str(row.get("subject_id") or "").strip()
        if not row_subj_id:
            scode = str(row.get("subject_code") or "").strip().lower()
            sname = str(row.get("subject_name") or row.get("subject") or "").strip().lower()
            s_obj = subj_by_code.get(scode) or subj_by_name.get(sname)
            if s_obj:
                row_subj_id = str(s_obj.id)
        if not row_subj_id or row_subj_id not in subj_by_id:
            skipped_rows.append(f"Row {idx}: subject not found")
            continue

        paper = paper_by_subj.get(row_subj_id)
        max_m = float(paper.max_marks) if paper and paper.max_marks else float(ex.total_marks or 100.0)

        raw_score = row.get("marks_obtained")
        if raw_score is None or str(raw_score).strip() == "":
            raw_score = row.get("marks")
        if raw_score is None or str(raw_score).strip() == "":
            raw_score = row.get("score")

        score_str = str(raw_score).strip() if raw_score is not None else ""
        score_up = score_str.upper()

        if score_up in {"AB", "ABSENT"}:
            entry_status = "ABSENT"
            marks_val = None
        elif score_up in {"EX", "EXEMPT", "EXEMPTED"}:
            entry_status = "EXEMPTED"
            marks_val = None
        elif score_str == "":
            entry_status = "PENDING"
            marks_val = None
        else:
            try:
                marks_val = float(score_str)
            except ValueError:
                skipped_rows.append(f"Row {idx}: invalid marks '{score_str}'")
                continue
            entry_status = "ENTERED"

        entries.append(
            MarkEntry(
                student_id=str(stu.id),
                subject_id=row_subj_id,
                paper_id=str(paper.id) if paper else None,
                marks_obtained=marks_val,
                max_marks=max_m,
                entry_status=entry_status,
                remarks=str(row.get("remarks") or "").strip() or None,
            )
        )

    if not entries:
        raise HTTPException(
            status_code=400,
            detail=f"No valid mark rows could be matched. {'; '.join(skipped_rows[:5])}",
        )

    res = save_batch_marks(
        payload=BatchMarksPayload(exam_id=exam_id, marks=entries),
        db=db,
        user=user,
    )
    res["skipped_count"] = len(skipped_rows)
    res["skipped_details"] = skipped_rows[:10]
    return res
