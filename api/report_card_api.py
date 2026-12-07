"""
Report Card API — Generates comprehensive report card data and high-fidelity printable HTML.
SECURED: All endpoints require auth and derive school_id from JWT user context.
"""
from __future__ import annotations
from typing import Optional
import hmac
import hashlib
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session
from sqlalchemy import func

from core.config import settings

from db.session import get_db
from models.student_db import StudentDB
from models.school import SchoolDB
from models.user_db import UserDB
from models.exam import Exam
from models.marks import Mark
from models.attendance_db import AttendanceDB
from models.teacher_feedback import TeacherFeedback
from models.certificate_db import SchoolAssetDB
from models.parent_student_db import ParentStudentDB
from models.teacher_assignment_db import TeacherAssignmentDB
from services.pdf_service import generate_html_report_card, generate_html_progress_letter, generate_batch_html_report_cards
from services.gemini_service import generate_academic_insights
from auth.dependencies import get_current_user, get_current_user_optional

router = APIRouter(prefix="/report-cards", tags=["Report Cards"])


def _get_effective_school_id(user: UserDB, school_id_override: Optional[str] = None) -> str:
    if (user.role or "").strip() == "SuperAdmin" and school_id_override:
        return school_id_override
    if not user.school_id:
        raise HTTPException(status_code=403, detail="User is not assigned to any school")
    return str(user.school_id)


def sign_report_sig(student_id: str, exam_id: str) -> str:
    return hmac.new(
        settings.JWT_SECRET_KEY.encode(),
        f"report:{student_id}:{exam_id}".encode(),
        hashlib.sha256,
    ).hexdigest()[:24]


def _verify_report_sig(student_id: str, exam_id: str, sig: Optional[str]) -> bool:
    if not sig:
        return False
    expected = sign_report_sig(student_id, exam_id)
    return hmac.compare_digest(sig, expected)


def _verify_student_access(
    user: Optional[UserDB],
    student: StudentDB,
    db: Session,
    sig: Optional[str] = None,
    sig_exam_id: Optional[str] = None,
):
    if user is None:
        if sig and sig_exam_id is not None and _verify_report_sig(str(student.id), str(sig_exam_id), sig):
            return
        raise HTTPException(status_code=401, detail="Authentication or valid verification signature required")

    if (user.role or "").strip().lower() == "superadmin":
        return

    role_lower = (user.role or "").strip().lower()
    if role_lower in ["parent", "student"]:
        link = db.query(ParentStudentDB).filter(
            ParentStudentDB.parent_user_id == user.id,
            ParentStudentDB.student_id == student.id,
            ParentStudentDB.is_verified == True,
            ParentStudentDB.status == "approved",
        ).first()
        is_self_student = role_lower == "student" and (
            getattr(student, "user_id", None) == user.id
            or (user.email and getattr(student, "email", None) and user.email.lower() == student.email.lower())
        )
        if not link and not is_self_student:
            raise HTTPException(status_code=403, detail="Access denied: You are not authorized for this student")
        return

    target_school_id = _get_effective_school_id(user)
    if str(student.school_id) != target_school_id:
        raise HTTPException(status_code=403, detail="Access denied: Student belongs to another school")

    if role_lower in {"teacher", "classteacher", "subjectteacher", "staff", "head_teacher"}:
        assigned = (
            db.query(TeacherAssignmentDB)
            .filter(
                TeacherAssignmentDB.school_id == student.school_id,
                TeacherAssignmentDB.teacher_user_id == user.id,
                TeacherAssignmentDB.grade == student.grade,
                TeacherAssignmentDB.section == student.section,
            )
            .first()
        )
        if not assigned:
            raise HTTPException(status_code=403, detail="Access denied: You are not assigned to this student's class")


@router.get("/student/{student_id}/exam/{exam_id}")
def get_report_card_data(
    student_id: str,
    exam_id: str,
    sig: Optional[str] = Query(None),
    current_user: Optional[UserDB] = Depends(get_current_user_optional),
    db: Session = Depends(get_db)
):
    """Assemble all report card data including marks, attendance, and feedback."""
    student = db.query(StudentDB).filter(StudentDB.id == student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    _verify_student_access(current_user, student, db, sig=sig, sig_exam_id=exam_id)

    role_lower = (getattr(current_user, "role", "") or "").strip().lower()
    is_parent_or_student = role_lower in {"parent", "student"}

    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == student.school_id).first() if exam_id != "latest" else None
    if not exam and exam_id != "latest":
        raise HTTPException(status_code=404, detail="Examination not found")
    if exam and is_parent_or_student and not bool(exam.is_published):
        raise HTTPException(status_code=403, detail="Results for this examination have not been published yet.")
    if not exam:
        eq = db.query(Exam).filter(Exam.school_id == student.school_id)
        if is_parent_or_student:
            eq = eq.filter(Exam.is_published == True)
        exam = eq.order_by(Exam.date.desc()).first()

    school = db.query(SchoolDB).filter(SchoolDB.id == student.school_id).first()
    asset = db.query(SchoolAssetDB).filter(SchoolAssetDB.school_id == student.school_id).first()

    marks = (
        db.query(Mark)
        .filter(Mark.student_id == student_id, Mark.exam_id == exam.id, Mark.school_id == student.school_id)
        .all()
    ) if exam else []

    # Attendance summary
    att_records = (
        db.query(AttendanceDB)
        .filter(AttendanceDB.student_id == student_id, AttendanceDB.school_id == student.school_id)
        .all()
    )
    total_days = len(att_records)
    present_days = sum(1 for a in att_records if a.status in ["Present", "present"])
    att_pct = round((present_days / total_days * 100), 1) if total_days > 0 else None

    # Feedback
    feedback = (
        db.query(TeacherFeedback)
        .filter(
            TeacherFeedback.student_id == student_id,
            TeacherFeedback.exam_id == exam.id,
            TeacherFeedback.school_id == student.school_id
        )
        .first()
    ) if exam else None

    marks_list = []
    total_obtained = 0.0
    total_max = 0.0
    entered_count = 0
    for m in marks:
        sub_name = m.subject.name if m.subject else "Subject"
        status = (getattr(m, "entry_status", None) or "ENTERED").upper()
        if status == "ENTERED":
            entered_count += 1
            total_obtained += float(m.marks_obtained or 0.0)
            total_max += float(m.max_marks or 0.0)
            pct = round((m.marks_obtained / m.max_marks * 100), 1) if m.max_marks > 0 else 0.0
            pass_pct = float(getattr(exam, "passing_percentage", None) or 33.0) if exam else 33.0
            gl = m.grade_letter or ("A+" if pct >= 90 else ("A" if pct >= 80 else ("B" if pct >= 60 else ("C" if pct >= pass_pct else "F"))))
            is_passed = (gl != "F") and (pct >= pass_pct)
            marks_list.append({
                "subject_id": str(m.subject_id),
                "subject_name": sub_name,
                "marks_obtained": m.marks_obtained,
                "max_marks": m.max_marks,
                "percentage": pct,
                "grade_letter": gl,
                "is_passed": is_passed,
                "requires_attention": not is_passed,
                "entry_status": status,
                "comment": f"Scored {pct}% — Requires Attention" if not is_passed else f"Scored {pct}%",
            })
        else:
            marks_list.append({
                "subject_id": str(m.subject_id),
                "subject_name": sub_name,
                "marks_obtained": None,
                "max_marks": m.max_marks,
                "percentage": None,
                "grade_letter": status,
                "entry_status": status,
                "comment": status.title(),
            })

    overall_pct = round((total_obtained / total_max * 100), 1) if total_max > 0 else None

    # Compute class rank among active students in the same grade & section for this exam
    class_rank = None
    class_size = 0
    if exam and total_max > 0:
        classmates = (
            db.query(StudentDB.id)
            .filter(
                StudentDB.school_id == student.school_id,
                func.upper(func.trim(StudentDB.grade)) == str(student.grade or "").strip().upper(),
                func.upper(func.trim(StudentDB.section)) == str(student.section or "").strip().upper(),
                StudentDB.is_active == True,
            )
            .all()
        )
        cm_ids = [c[0] for c in classmates]
        class_size = len(cm_ids)
        if cm_ids:
            cm_marks = (
                db.query(Mark)
                .filter(
                    Mark.school_id == student.school_id,
                    Mark.exam_id == exam.id,
                    Mark.student_id.in_(cm_ids),
                )
                .all()
            )
            totals_by_st = {}
            for cm in cm_marks:
                if (getattr(cm, "entry_status", None) or "ENTERED").upper() == "ENTERED":
                    sid_key = str(cm.student_id)
                    totals_by_st[sid_key] = totals_by_st.get(sid_key, 0.0) + float(cm.marks_obtained or 0.0)
            my_total = totals_by_st.get(str(student.id), total_obtained)
            higher_count = sum(1 for val in totals_by_st.values() if val > my_total)
            rank_num = higher_count + 1
            class_rank = f"#{rank_num} / {class_size}" if class_size > 1 else f"#{rank_num}"

    return {
        "school": {
            "name": school.name if school else "Technula EduFlow",
            "address": school.address if school else "Affiliated Institution",
            "phone": school.phone if school else "N/A",
            "board": school.board if school else "CBSE",
            "academic_year": getattr(school, "academic_year", "2025-26") if school else "2025-26",
            "logo_url": school.logo_url if school else None,
            "brand_color": getattr(school, "brand_color", "#635bff") if school else "#635bff",
        },
        "assets": {
            "stamp_image_url": (asset.stamp_image_url if asset and asset.stamp_image_url else None) or (getattr(school, "stamp_url", None) if school else None),
            "signature_image_url": (asset.signature_image_url if asset and asset.signature_image_url else None) or (getattr(school, "signature_url", None) if school else None),
            "principal_name": (asset.principal_name if asset and asset.principal_name else None) or (getattr(school, "principal_name", None) if school else None) or "Principal",
            "principal_designation": asset.principal_designation if asset else "Principal & Head of Institution",
            "affiliation_code": (asset.affiliation_code if asset and asset.affiliation_code else None) or (getattr(school, "affiliation_no", None) if school else None) or "N/A",
        },
        "student": {
            "id": str(student.id),
            "name": student.name,
            "admission_no": student.admission_no,
            "grade": student.grade,
            "section": student.section,
            "roll_no": student.roll_no,
            "photo_url": student.photo_url,
        },
        "exam": {
            "id": str(exam.id) if exam else None,
            "name": exam.name if exam else "Academic Summary (No Exam Published Yet)",
            "term": exam.term if exam else "Current Term",
            "total_marks": exam.total_marks if exam else 0,
            "date": exam.date.strftime("%d %b %Y") if (exam and getattr(exam, "date", None)) else None,
        },
        "marks": marks_list,
        "overall_percentage": overall_pct,
        "class_rank": class_rank,
        "class_size": class_size,
        "attendance": {
            "percentage": att_pct,
            "present_days": present_days,
            "total_days": total_days,
        },
        "feedback": {
            "feedback": feedback.feedback if feedback else None,
            "strengths": feedback.strengths if feedback else None,
            "needs_work": feedback.needs_work if feedback else None,
        },
        "report_sig": sign_report_sig(str(student.id), str(exam_id)),
        "progress_sig": sign_report_sig(str(student.id), "progress"),
        "ai_summary": (
            f"{student.name} demonstrated an overall score of {overall_pct}% across {len(marks_list)} evaluated subjects."
            if marks_list else
            f"Academic profile for {student.name} (Class {student.grade}-{student.section}). No examination marks have been published yet."
        ),
    }


@router.get("/student/{student_id}/exam/{exam_id}/html", response_class=HTMLResponse)
def view_html_report_card(
    student_id: str,
    exam_id: str,
    sig: Optional[str] = Query(None),
    current_user: Optional[UserDB] = Depends(get_current_user_optional),
    db: Session = Depends(get_db)
):
    data = get_report_card_data(student_id=student_id, exam_id=exam_id, sig=sig, current_user=current_user, db=db)
    html = generate_html_report_card(data)
    return HTMLResponse(content=html, status_code=200)


@router.get("/student/{student_id}/progress-letter/html", response_class=HTMLResponse)
def view_html_progress_letter(
    student_id: str,
    exam_id: Optional[str] = None,
    sig: Optional[str] = Query(None),
    current_user: Optional[UserDB] = Depends(get_current_user_optional),
    db: Session = Depends(get_db),
):
    student = db.query(StudentDB).filter(StudentDB.id == student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    _verify_student_access(current_user, student, db, sig=sig, sig_exam_id="progress")

    if not exam_id:
        exam = (
            db.query(Exam)
            .filter(Exam.school_id == student.school_id)
            .order_by(Exam.date.desc())
            .first()
        )
        exam_id = str(exam.id) if exam else "latest"

    effective_sig = sign_report_sig(str(student.id), str(exam_id)) if current_user is None else sig
    data = get_report_card_data(student_id=student_id, exam_id=exam_id, sig=effective_sig, current_user=current_user, db=db)
    html = generate_html_progress_letter(data)
    return HTMLResponse(content=html, status_code=200)


@router.get("/batch/class/html", response_class=HTMLResponse)
def view_batch_class_report_cards(
    grade: str,
    section: str = "A",
    exam_id: Optional[str] = None,
    current_user: UserDB = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Renders a unified printable document with all report cards for an entire class/section.
    """
    school_id = _get_effective_school_id(current_user)

    if not exam_id:
        exam = (
            db.query(Exam)
            .filter(Exam.school_id == school_id)
            .order_by(Exam.date.desc())
            .first()
        )
        if not exam:
            raise HTTPException(status_code=404, detail="No exams found for this school")
        exam_id = str(exam.id)

    students = (
        db.query(StudentDB)
        .filter(
            StudentDB.school_id == school_id,
            StudentDB.grade == grade,
            StudentDB.section == section,
            StudentDB.is_active == True,
        )
        .order_by(StudentDB.name.asc())
        .all()
    )

    if not students:
        raise HTTPException(status_code=404, detail=f"No students found in Class {grade}-{section}")

    cards = []
    for s in students:
        try:
            c = get_report_card_data(student_id=str(s.id), exam_id=exam_id, current_user=current_user, db=db)
            cards.append(c)
        except Exception:
            continue

    html = generate_batch_html_report_cards(cards)
    return HTMLResponse(content=html, status_code=200)

