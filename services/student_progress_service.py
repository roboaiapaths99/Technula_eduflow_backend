"""
Unified Student Progress & AI Insights Service.
Single authoritative source for Admin, Teacher, and Parent Mobile student analytics.
Reuses Exam, ExamPaperDB, Mark, Subject, AttendanceDB, marks_auth_service, and gemini_service.
"""
from __future__ import annotations
import hashlib
import json
from datetime import date, datetime
from typing import Optional, List, Dict, Any, Tuple
from fastapi import HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func

from models.school import SchoolDB
from models.student_db import StudentDB
from models.user_db import UserDB
from models.exam import Exam
from models.exam_paper_db import ExamPaperDB
from models.marks import Mark
from models.subject import Subject
from models.attendance_db import AttendanceDB
from models.parent_student_db import ParentStudentDB
from services.marks_auth_service import (
    get_teacher_assignments_for_marks,
    get_school_academic_year,
)

# Simple in-process cache keyed by (student_id, scope_key, fingerprint)
_AI_SUMMARY_CACHE: Dict[Tuple[str, str, str], Dict[str, Any]] = {}


def _pct_to_grade(pct: float) -> str:
    if pct >= 91:
        return "A1"
    if pct >= 81:
        return "A2"
    if pct >= 71:
        return "B1"
    if pct >= 61:
        return "B2"
    if pct >= 51:
        return "C1"
    if pct >= 41:
        return "C2"
    if pct >= 33:
        return "D"
    return "E"


def _authorize_progress_access(
    db: Session,
    current_user: UserDB,
    student: StudentDB,
    academic_year: str,
) -> Dict[str, Any]:
    """
    Enforce backend RBAC + school isolation:
    - Admin / Principal / SuperAdmin: full school access (published + unpublished).
    - Teacher: ClassTeacher sees all subjects + attendance for assigned class/section;
               SubjectTeacher sees only assigned subjects + authorized attendance.
               Combined assignments yield union of valid permissions.
    - Parent: verified & approved link only; strictly published results only; no teacher-only notes.
    """
    role = (current_user.role or "").strip()
    role_lower = role.lower()

    if role_lower != "superadmin" and str(current_user.school_id) != str(student.school_id):
        raise HTTPException(status_code=403, detail="Cross-school student analytics access denied")

    if role_lower in ("superadmin", "admin", "principal", "principal_admin", "school_admin", "accountant"):
        return {
            "scope": "ADMIN",
            "published_only": False,
            "allowed_subject_ids": None,  # None = all
            "can_view_attendance": True,
            "parent_safe": False,
        }

    if role_lower == "parent":
        link = (
            db.query(ParentStudentDB)
            .filter(
                ParentStudentDB.parent_user_id == current_user.id,
                ParentStudentDB.student_id == student.id,
                ParentStudentDB.is_verified == True,
                func.lower(ParentStudentDB.status) == "approved",
            )
            .first()
        )
        if not link:
            raise HTTPException(status_code=403, detail="You are not authorized to view this student's progress")
        return {
            "scope": "PARENT",
            "published_only": True,
            "allowed_subject_ids": None,
            "can_view_attendance": True,
            "parent_safe": True,
        }

    # Teacher (ClassTeacher / SubjectTeacher / Teacher)
    assignments = get_teacher_assignments_for_marks(
        db, current_user, academic_year=academic_year
    )
    st_grade = (student.grade or "").strip().upper()
    st_sec = (student.section or "").strip().upper()

    is_class_teacher = False
    allowed_subjects: set[str] = set()
    has_any_class_match = False

    for a in assignments:
        a_grade = (a.grade or "").strip().upper()
        a_sec = (a.section or "").strip().upper()
        if a_grade != st_grade:
            continue
        if a_sec not in ("", "ALL", st_sec):
            continue
        has_any_class_match = True
        if (a.role_type or "").lower() == "classteacher" or not a.subject_id:
            is_class_teacher = True
        if a.subject_id:
            allowed_subjects.add(str(a.subject_id))

    if not has_any_class_match:
        raise HTTPException(status_code=403, detail="You are not assigned to this student's class/section")

    return {
        "scope": "TEACHER",
        "published_only": False,
        "allowed_subject_ids": None if is_class_teacher else allowed_subjects,
        "can_view_attendance": True,
        "parent_safe": False,
    }


def _build_rule_based_ai_summary(
    student_name: str,
    academic: Dict[str, Any],
    attendance: Dict[str, Any],
    parent_safe: bool,
) -> Dict[str, Any]:
    """Deterministic, evidence-backed summary when Gemini is unavailable or offline."""
    insights: List[Dict[str, str]] = []
    recommendations: List[str] = []

    latest_pct = academic.get("latest_percentage")
    prev_pct = academic.get("previous_percentage")
    delta_pct = academic.get("delta_percentage")
    latest_exam = academic.get("latest_exam_name") or "latest examination"
    prev_exam = academic.get("previous_exam_name") or "previous examination"

    latest_obt = academic.get("latest_obtained")
    latest_max = academic.get("latest_max_marks")
    prev_obt = academic.get("previous_obtained")
    prev_max = academic.get("previous_max_marks")

    if latest_pct is not None and prev_pct is not None and delta_pct is not None:
        if latest_max and prev_max and abs(latest_max - prev_max) < 0.01 and latest_obt is not None and prev_obt is not None:
            diff_m = round(latest_obt - prev_obt, 1)
            diff_lbl = f"{int(abs(diff_m)) if float(abs(diff_m)).is_integer() else abs(diff_m)}"
            if diff_m > 0:
                insights.append({
                    "type": "positive",
                    "text": f"Your child scored {diff_lbl} marks more than {prev_exam} ({latest_obt:g}/{latest_max:g} vs {prev_obt:g}/{prev_max:g}).",
                })
            elif diff_m < 0:
                insights.append({
                    "type": "attention",
                    "text": f"Your child scored {diff_lbl} marks less than {prev_exam} ({latest_obt:g}/{latest_max:g} vs {prev_obt:g}/{prev_max:g}).",
                })
            else:
                insights.append({
                    "type": "neutral",
                    "text": f"Your child scored the same marks as {prev_exam} ({latest_obt:g}/{latest_max:g}).",
                })
        else:
            if delta_pct >= 2.0:
                insights.append({
                    "type": "positive",
                    "text": f"Your child's score improved from {prev_pct:.0f}% in {prev_exam} to {latest_pct:.0f}% in {latest_exam}.",
                })
            elif delta_pct <= -2.0:
                insights.append({
                    "type": "attention",
                    "text": f"Your child's score decreased from {prev_pct:.0f}% in {prev_exam} to {latest_pct:.0f}% in {latest_exam}.",
                })
            else:
                insights.append({
                    "type": "neutral",
                    "text": f"Your child's score stayed steady at {latest_pct:.0f}% in {latest_exam}.",
                })
    elif latest_pct is not None:
        insights.append({
            "type": "neutral",
            "text": f"Your child scored {latest_pct:.0f}% in {latest_exam}.",
        })
    else:
        insights.append({
            "type": "neutral",
            "text": "No published test marks are available yet.",
        })

    # Subject-level change (plain language)
    subj_comp = academic.get("subject_comparison") or []
    best_imp = None
    biggest_drop = None
    for s in subj_comp:
        d = s.get("delta")
        if d is not None:
            if best_imp is None or d > best_imp["delta"]:
                best_imp = s
            if biggest_drop is None or d < biggest_drop["delta"]:
                biggest_drop = s

    if best_imp and best_imp["delta"] >= 3.0:
        if best_imp.get("same_max_marks") and best_imp.get("previous_obtained") is not None and best_imp.get("latest_obtained") is not None:
            insights.append({
                "type": "positive",
                "text": f"{best_imp['subject']} marks improved from {best_imp['previous_obtained']:g} to {best_imp['latest_obtained']:g} out of {best_imp['latest_max_marks']:g}.",
            })
        else:
            insights.append({
                "type": "positive",
                "text": f"{best_imp['subject']} improved from {best_imp['previous_percentage']:.0f}% to {best_imp['latest_percentage']:.0f}%.",
            })
    if biggest_drop and biggest_drop["delta"] <= -3.0:
        if biggest_drop.get("same_max_marks") and biggest_drop.get("previous_obtained") is not None and biggest_drop.get("latest_obtained") is not None:
            insights.append({
                "type": "attention",
                "text": f"{biggest_drop['subject']} marks decreased from {biggest_drop['previous_obtained']:g} to {biggest_drop['latest_obtained']:g}.",
            })
        else:
            insights.append({
                "type": "attention",
                "text": f"{biggest_drop['subject']} decreased from {biggest_drop['previous_percentage']:.0f}% to {biggest_drop['latest_percentage']:.0f}%.",
            })

    att_pct = attendance.get("latest_percentage")
    working = attendance.get("working_days", 0)
    present = attendance.get("present_days", 0)
    absent = attendance.get("absent_days", 0)
    if working > 0 and att_pct is not None:
        if present == working:
            att_line = f"Your child was present on all {working} recorded attendance days."
        else:
            att_line = f"Your child attended {present} out of {working} recorded school days ({absent} absent)."
        insights.append({
            "type": "attention" if att_pct < 75 else "positive",
            "text": att_line,
        })
        if attendance.get("consecutive_absence_streak", 0) >= 3:
            insights.append({
                "type": "attention",
                "text": f"Your child was absent for {attendance['consecutive_absence_streak']} days in a row.",
            })

    strongest = [s["subject"] for s in (academic.get("strongest_subjects") or [])[:2]]
    weakest = [s["subject"] for s in (academic.get("weakest_subjects") or [])[:2]]

    if weakest:
        recommendations.append(
            f"Focus guided revision and practice exercises on {', '.join(weakest)}."
            if parent_safe
            else f"Schedule targeted concept reinforcement and formative check-ins for {', '.join(weakest)}."
        )
    if strongest:
        recommendations.append(
            f"Encourage continued strength in {', '.join(strongest)}."
        )
    if att_pct is not None and att_pct < 75:
        recommendations.append("Monitor daily school attendance to stay above the 75% threshold.")
    if not recommendations:
        recommendations.append("Maintain regular revision habits and consistent classroom attendance.")

    summary_parts = [i["text"] for i in insights[:2]]
    summary_text = " ".join(summary_parts) if summary_parts else f"Progress profile initialized for {student_name}."

    what_is_going_well = [i["text"] for i in insights if i["type"] == "positive"]
    if not what_is_going_well and strongest:
        what_is_going_well = [f"Strong performance in {', '.join(strongest)}."]
    areas_for_improvement = [i["text"] for i in insights if i["type"] == "attention"]
    if not areas_for_improvement and weakest:
        areas_for_improvement = [f"Additional revision needed in {', '.join(weakest)}."]

    next_learning_steps = []
    if weakest:
        next_learning_steps.append(f"Review recent test mistakes in {', '.join(weakest)} for 15-20 minutes daily.")
    if len(academic.get("exam_history") or []) >= 2:
        next_learning_steps.append("Compare topic-wise marks between the last two exams before the next assessment.")
    if att_pct is not None and att_pct < 85:
        next_learning_steps.append("Aim for consistent attendance across upcoming school weeks.")
    if not next_learning_steps:
        next_learning_steps.append("Continue steady weekly revision and celebrate consistent progress.")

    return {
        "summary": summary_text,
        "strengths": strongest,
        "areas_requiring_support": weakest,
        "what_is_going_well": what_is_going_well,
        "areas_for_improvement": areas_for_improvement,
        "insights": insights,
        "recommendations": recommendations,
        "next_learning_steps": next_learning_steps,
        "ai_source": "rule_based_analytics",
    }


def _maybe_enhance_with_gemini(
    student_name: str,
    academic: Dict[str, Any],
    attendance: Dict[str, Any],
    fallback: Dict[str, Any],
    cache_key: Tuple[str, str, str],
    parent_safe: bool,
) -> Dict[str, Any]:
    if cache_key in _AI_SUMMARY_CACHE:
        return _AI_SUMMARY_CACHE[cache_key]

    try:
        from services.gemini_service import gemini_service
        if not getattr(gemini_service, "is_configured", False) or not getattr(gemini_service, "model", None):
            return fallback

        prompt = (
            f"You are an educational analytics assistant. Summarize progress for student {student_name} in 2 concise, "
            f"constructive sentences using ONLY these verified numbers. Do NOT invent scores, do NOT claim attendance caused "
            f"academic decline, and {'use parent-friendly home support language' if parent_safe else 'use educator language'}.\n"
            f"Latest Exam: {academic.get('latest_exam_name')} ({academic.get('latest_percentage')}%), "
            f"Previous Exam: {academic.get('previous_exam_name')} ({academic.get('previous_percentage')}%), "
            f"Strongest: {fallback['strengths']}, Support Needed: {fallback['areas_requiring_support']}, "
            f"Attendance: {attendance.get('latest_percentage')}% ({attendance.get('present_days')}/{attendance.get('working_days')} days)."
        )
        resp = gemini_service.model.generate_content(prompt)
        text = (getattr(resp, "text", None) or "").strip()
        if text:
            enhanced = {**fallback, "summary": text, "ai_source": "gemini_verified"}
            _AI_SUMMARY_CACHE[cache_key] = enhanced
            return enhanced
    except Exception:
        pass
    return fallback


def compute_student_progress_analytics(
    db: Session,
    current_user: UserDB,
    student_id: str,
    academic_year: Optional[str] = None,
    term: Optional[str] = None,
    exam_id: Optional[str] = None,
    subject_id: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
) -> Dict[str, Any]:
    student = db.query(StudentDB).filter(StudentDB.id == student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    school_id = str(student.school_id)
    school_year = get_school_academic_year(db, school_id)
    exam_years_rows = (
        db.query(Exam.academic_year)
        .filter(Exam.school_id == school_id, Exam.academic_year != None)
        .distinct()
        .all()
    )
    available_years = sorted(
        {str(r[0]).strip() for r in exam_years_rows if r and r[0]} | {school_year},
        reverse=True,
    )
    eff_year = (academic_year or "").strip() or school_year
    auth = _authorize_progress_access(db, current_user, student, eff_year)

    # ── 1. Examinations & Marks ────────────────────────────────
    exam_q = db.query(Exam).filter(Exam.school_id == school_id)
    if eff_year and eff_year.upper() != "ALL":
        exam_q = exam_q.filter((Exam.academic_year == eff_year) | (Exam.academic_year == None))
    if term and term.upper() != "ALL":
        exam_q = exam_q.filter(func.lower(Exam.term) == term.strip().lower())
    if exam_id and exam_id.upper() != "ALL":
        exam_q = exam_q.filter(Exam.id == exam_id)
    if auth["published_only"]:
        exam_q = exam_q.filter(
            (Exam.is_published == True) | (Exam.lifecycle_status.in_(["PUBLISHED", "LOCKED"]))
        )
    exams = exam_q.order_by(Exam.date.asc(), Exam.created_at.asc()).all()
    exam_ids = [e.id for e in exams]

    subjects_map = {
        str(s.id): s
        for s in db.query(Subject).filter(Subject.school_id == school_id).all()
    }

    marks_rows = []
    papers_by_id: Dict[str, ExamPaperDB] = {}
    if exam_ids:
        papers = db.query(ExamPaperDB).filter(ExamPaperDB.exam_id.in_(exam_ids)).all()
        papers_by_id = {str(p.id): p for p in papers}
        marks_rows = (
            db.query(Mark)
            .filter(Mark.student_id == student.id, Mark.exam_id.in_(exam_ids))
            .all()
        )

    marks_by_exam: Dict[str, List[Mark]] = {}
    for m in marks_rows:
        marks_by_exam.setdefault(str(m.exam_id), []).append(m)

    exam_history: List[Dict[str, Any]] = []
    subject_timeline: Dict[str, Dict[str, Any]] = {}

    for ex in exams:
        ex_marks = marks_by_exam.get(str(ex.id), [])
        ex_obtained = 0.0
        ex_max = 0.0
        entered_count = 0
        subject_items = []
        status_counts = {"ENTERED": 0, "ABSENT": 0, "PENDING": 0, "EXEMPTED": 0, "NOT_APPLICABLE": 0}

        for m in ex_marks:
            subj_id_str = str(m.subject_id)
            if auth["allowed_subject_ids"] is not None and subj_id_str not in auth["allowed_subject_ids"]:
                continue
            if subject_id and subject_id.upper() != "ALL" and subj_id_str != str(subject_id):
                continue

            paper = papers_by_id.get(str(m.paper_id)) if m.paper_id else None
            max_m = float(paper.max_marks) if (paper and paper.max_marks) else 100.0
            pass_m = float(paper.passing_marks) if (paper and paper.passing_marks is not None) else (0.33 * max_m)
            entry_st = (m.entry_status or ("ENTERED" if m.marks_obtained is not None else "PENDING")).upper()
            status_counts[entry_st] = status_counts.get(entry_st, 0) + 1

            subj_obj = subjects_map.get(subj_id_str)
            subj_name = subj_obj.name if subj_obj else "Subject"

            if entry_st == "ENTERED" and m.marks_obtained is not None:
                obt = float(m.marks_obtained)
                pct = round((obt / max_m) * 100.0, 1) if max_m > 0 else 0.0
                ex_obtained += obt
                ex_max += max_m
                entered_count += 1
                passed = obt >= pass_m
                subject_items.append({
                    "subject_id": subj_id_str,
                    "subject": subj_name,
                    "obtained": round(obt, 2),
                    "max_marks": round(max_m, 2),
                    "percentage": pct,
                    "grade": _pct_to_grade(pct),
                    "entry_status": "ENTERED",
                    "result": "PASS" if passed else "NEEDS_ATTENTION",
                })
                st_entry = subject_timeline.setdefault(subj_id_str, {"subject_id": subj_id_str, "subject": subj_name, "scores": []})
                st_entry["scores"].append({
                    "exam_id": str(ex.id),
                    "exam_name": ex.name,
                    "exam_date": str(ex.date),
                    "percentage": pct,
                    "obtained": round(obt, 2),
                    "max_marks": round(max_m, 2),
                })
            else:
                # Non-entered mark (PENDING, ABSENT, EXEMPTED, NOT_APPLICABLE) — never treated as 0%
                subject_items.append({
                    "subject_id": subj_id_str,
                    "subject": subj_name,
                    "obtained": None,
                    "max_marks": round(max_m, 2),
                    "percentage": None,
                    "grade": entry_st,
                    "entry_status": entry_st,
                    "result": entry_st,
                })

        if entered_count > 0 or subject_items:
            norm_pct = round((ex_obtained / ex_max) * 100.0, 1) if ex_max > 0 else None
            has_fail = any(si["entry_status"] == "ENTERED" and si["result"] == "NEEDS_ATTENTION" for si in subject_items)
            exam_history.append({
                "exam_id": str(ex.id),
                "exam_name": ex.name,
                "term": ex.term,
                "academic_year": ex.academic_year or eff_year,
                "date": str(ex.date),
                "obtained": round(ex_obtained, 2) if entered_count > 0 else None,
                "max_marks": round(ex_max, 2) if entered_count > 0 else None,
                "percentage": norm_pct,
                "grade": _pct_to_grade(norm_pct) if norm_pct is not None else "N/A",
                "result": ("NEEDS_ATTENTION" if has_fail else "PASS") if norm_pct is not None else "PENDING",
                "entered_subjects": entered_count,
                "status_counts": status_counts,
                "subjects": subject_items,
            })

    completed_exams = [e for e in exam_history if e["percentage"] is not None]
    latest_exam = completed_exams[-1] if completed_exams else None
    prev_exam = completed_exams[-2] if len(completed_exams) >= 2 else None
    delta_pct = (
        round(latest_exam["percentage"] - prev_exam["percentage"], 1)
        if (latest_exam and prev_exam)
        else None
    )

    if delta_pct is None:
        acad_trend = "insufficient_data"
    elif delta_pct >= 2.0:
        acad_trend = "improving"
    elif delta_pct <= -2.0:
        acad_trend = "declining"
    else:
        acad_trend = "stable"

    subject_comparison = []
    for sid, st_data in subject_timeline.items():
        scores = st_data["scores"]
        latest_s = scores[-1]
        prev_s = scores[-2] if len(scores) >= 2 else None
        avg_s = round(sum(x["percentage"] for x in scores) / len(scores), 1)
        s_delta = round(latest_s["percentage"] - prev_s["percentage"], 1) if prev_s else None
        same_max = bool(prev_s and abs(float(latest_s["max_marks"]) - float(prev_s["max_marks"])) < 0.01)
        marks_delta = round(float(latest_s["obtained"]) - float(prev_s["obtained"]), 1) if same_max else None
        subject_comparison.append({
            "subject_id": sid,
            "subject": st_data["subject"],
            "latest_percentage": latest_s["percentage"],
            "latest_obtained": latest_s["obtained"],
            "latest_max_marks": latest_s["max_marks"],
            "previous_percentage": prev_s["percentage"] if prev_s else None,
            "previous_obtained": prev_s["obtained"] if prev_s else None,
            "previous_max_marks": prev_s["max_marks"] if prev_s else None,
            "same_max_marks": same_max,
            "marks_delta": marks_delta,
            "average_percentage": avg_s,
            "delta": s_delta,
            "exams": scores,
        })

    sorted_by_latest = sorted(subject_comparison, key=lambda x: x["latest_percentage"], reverse=True)
    strongest_subjects = [s for s in sorted_by_latest if s["latest_percentage"] >= 60][:3]
    weakest_subjects = [s for s in reversed(sorted_by_latest) if s["latest_percentage"] < 60][:3]
    if not weakest_subjects and len(sorted_by_latest) > 1:
        weakest_subjects = [sorted_by_latest[-1]]

    academic_block = {
        "latest_percentage": latest_exam["percentage"] if latest_exam else None,
        "latest_obtained": latest_exam["obtained"] if latest_exam else None,
        "latest_max_marks": latest_exam["max_marks"] if latest_exam else None,
        "latest_exam_name": latest_exam["exam_name"] if latest_exam else None,
        "latest_grade": latest_exam["grade"] if latest_exam else None,
        "previous_percentage": prev_exam["percentage"] if prev_exam else None,
        "previous_obtained": prev_exam["obtained"] if prev_exam else None,
        "previous_max_marks": prev_exam["max_marks"] if prev_exam else None,
        "previous_exam_name": prev_exam["exam_name"] if prev_exam else None,
        "delta_percentage": delta_pct,
        "trend": acad_trend,
        "exam_history": exam_history,
        "line_graph": [
            {
                "label": e["exam_name"],
                "value": e["percentage"],
                "obtained": e["obtained"],
                "max_marks": e["max_marks"],
                "date": e["date"],
            }
            for e in completed_exams
        ],
        "subject_comparison": subject_comparison,
        "strongest_subjects": strongest_subjects,
        "weakest_subjects": weakest_subjects,
    }

    # ── 2. Attendance Progress ─────────────────────────────────
    att_q = db.query(AttendanceDB).filter(AttendanceDB.student_id == student.id)
    if start_date:
        try:
            att_q = att_q.filter(AttendanceDB.date >= date.fromisoformat(start_date[:10]))
        except ValueError:
            pass
    if end_date:
        try:
            att_q = att_q.filter(AttendanceDB.date <= date.fromisoformat(end_date[:10]))
        except ValueError:
            pass
    att_rows = att_q.order_by(AttendanceDB.date.asc()).all()

    present_days = 0
    absent_days = 0
    leave_days = 0
    late_days = 0
    monthly_map: Dict[str, Dict[str, Any]] = {}
    max_absent_streak = 0
    cur_streak = 0
    history_rows = []

    for r in att_rows:
        st_raw = (r.status or "").strip()
        st_lower = st_raw.lower()
        is_present = st_lower in ("present", "late", "half_day", "half day")
        is_leave = st_lower in ("leave", "excused", "medical")
        is_absent = st_lower == "absent"

        if st_lower == "late":
            late_days += 1
        if is_present:
            present_days += 1
            cur_streak = 0
        elif is_leave:
            leave_days += 1
            cur_streak = 0
        elif is_absent:
            absent_days += 1
            cur_streak += 1
            if cur_streak > max_absent_streak:
                max_absent_streak = cur_streak

        ym = r.date.strftime("%Y-%m")
        m_entry = monthly_map.setdefault(ym, {
            "month": ym,
            "label": r.date.strftime("%b %Y"),
            "present": 0,
            "absent": 0,
            "leave": 0,
            "working_days": 0,
        })
        if is_present or is_absent or is_leave:
            m_entry["working_days"] += 1
        if is_present:
            m_entry["present"] += 1
        elif is_absent:
            m_entry["absent"] += 1
        elif is_leave:
            m_entry["leave"] += 1

        history_rows.append({
            "date": r.date.isoformat(),
            "status": st_raw,
        })

    working_days = present_days + absent_days + leave_days
    att_pct = round((present_days / working_days) * 100.0, 1) if working_days > 0 else None

    monthly_trend = []
    for ym in sorted(monthly_map.keys()):
        m = monthly_map[ym]
        wd = m["working_days"]
        pct = round((m["present"] / wd) * 100.0, 1) if wd > 0 else 0.0
        monthly_trend.append({**m, "percentage": pct})

    att_delta = None
    if len(monthly_trend) >= 2:
        att_delta = round(monthly_trend[-1]["percentage"] - monthly_trend[-2]["percentage"], 1)

    period_label = (
        f"{start_date} to {end_date}"
        if (start_date or end_date)
        else (f"{att_rows[0].date.strftime('%b %Y')} – {att_rows[-1].date.strftime('%b %Y')}" if att_rows else "No records")
    )

    attendance_block = {
        "latest_percentage": att_pct,
        "period_label": period_label,
        "present_days": present_days,
        "absent_days": absent_days,
        "leave_days": leave_days,
        "late_days": late_days,
        "working_days": working_days,
        "recorded_working_days": working_days,
        "working_days_label": "Recorded Working Days",
        "delta_percentage": att_delta,
        "consecutive_absence_streak": max_absent_streak,
        "low_attendance_flag": bool(att_pct is not None and att_pct < 75.0),
        "monthly_trend": monthly_trend,
        "history": list(reversed(history_rows[-60:])),
    }

    # ── 3. AI Insights (Cached + Resilient Fallback) ───────────
    fallback_ai = _build_rule_based_ai_summary(
        student.name, academic_block, attendance_block, auth["parent_safe"]
    )
    fp_raw = json.dumps({
        "exam": [(e["exam_id"], e["percentage"]) for e in completed_exams],
        "att": (working_days, present_days, absent_days),
        "subj": [(s["subject_id"], s["latest_percentage"]) for s in subject_comparison],
    }, sort_keys=True)
    fp = hashlib.sha256(fp_raw.encode("utf-8")).hexdigest()[:16]
    ai_block = _maybe_enhance_with_gemini(
        student.name,
        academic_block,
        attendance_block,
        fallback_ai,
        (str(student.id), auth["scope"], fp),
        auth["parent_safe"],
    )

    # Derive display academic year from actual exam/attendance dates when school session is behind
    display_year = eff_year
    ref_dates = [e.date for e in exams if e.date] + [r.date for r in att_rows if r.date]
    if ref_dates:
        latest_dt = max(ref_dates)
        y_start = latest_dt.year if latest_dt.month >= 4 else latest_dt.year - 1
        date_session = f"{y_start}-{str(y_start + 1)[-2:]}"
        if date_session > display_year:
            display_year = date_session

    return {
        "student": {
            "id": str(student.id),
            "name": student.name,
            "admission_no": student.admission_no,
            "grade": student.grade,
            "section": student.section,
        },
        "academic_year": display_year,
        "school_configured_year": school_year,
        "available_academic_years": available_years,
        "access_scope": auth["scope"],
        "academic": academic_block,
        "attendance": attendance_block,
        "ai_insights": ai_block,
    }
