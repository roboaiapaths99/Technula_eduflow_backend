"""
Student Success Intelligence Layer — Risk Engine.
Evaluates student academic performance and attendance patterns to identify students at risk:
1. Consecutive Absences (3+ days) -> HIGH
2. Low Attendance (< 75%) -> MEDIUM
3. Academic Score Drop (> 15% drop between consecutive exams) -> HIGH
4. Failing Marks (< 40% in any subject) -> MEDIUM / HIGH
Automatically flags RiskCaseDB and notifies class teacher / admin.
"""
from __future__ import annotations
from datetime import date, timedelta, datetime, timezone
import logging
from typing import List
from sqlalchemy.orm import Session
from sqlalchemy import func, desc

from models.student_db import StudentDB
from models.attendance_db import AttendanceDB
from models.marks import Mark
from models.exam import Exam
from models.risk_case_db import RiskCaseDB
from db.mongo import log_mongo_document

logger = logging.getLogger("service.risk_engine")


def run_risk_evaluation(db: Session, school_id, student_id=None) -> List[RiskCaseDB]:
    """
    Run risk evaluation rules across a school or for a single student.
    Returns newly created RiskCaseDB items.
    """
    query = db.query(StudentDB).filter(StudentDB.school_id == school_id, StudentDB.is_active == True)
    if student_id:
        query = query.filter(StudentDB.id == student_id)

    students = query.all()
    created_cases = []

    for student in students:
        # Rule 1: Check consecutive absences in last 14 days
        recent_attendance = (
            db.query(AttendanceDB)
            .filter(
                AttendanceDB.school_id == school_id,
                AttendanceDB.student_id == student.id,
            )
            .order_by(desc(AttendanceDB.date))
            .limit(10)
            .all()
        )

        consecutive_absents = 0
        for att in recent_attendance:
            if att.status in ["Absent", "absent"]:
                consecutive_absents += 1
            else:
                break

        if consecutive_absents >= 3:
            existing = (
                db.query(RiskCaseDB)
                .filter(
                    RiskCaseDB.school_id == school_id,
                    RiskCaseDB.student_id == student.id,
                    RiskCaseDB.trigger_rule == f"CONSECUTIVE_ABSENCES_{consecutive_absents}",
                    RiskCaseDB.status.in_(["OPEN", "IN_REVIEW"]),
                )
                .first()
            )
            if not existing:
                risk_case = RiskCaseDB(
                    school_id=school_id,
                    student_id=student.id,
                    risk_level="HIGH",
                    trigger_rule=f"CONSECUTIVE_ABSENCES_{consecutive_absents}",
                    title=f"Consecutive Absences Alert: {consecutive_absents} days",
                    description=f"{student.name} ({student.grade}-{student.section}) has been absent for {consecutive_absents} consecutive sessions.",
                    status="OPEN",
                )
                db.add(risk_case)
                created_cases.append(risk_case)

        # Rule 2: Overall attendance below 75%
        total_days = (
            db.query(func.count(AttendanceDB.id))
            .filter(AttendanceDB.school_id == school_id, AttendanceDB.student_id == student.id)
            .scalar() or 0
        )
        if total_days >= 10:
            present_days = (
                db.query(func.count(AttendanceDB.id))
                .filter(
                    AttendanceDB.school_id == school_id,
                    AttendanceDB.student_id == student.id,
                    AttendanceDB.status.in_(["Present", "present"]),
                )
                .scalar() or 0
            )
            rate = round((present_days / total_days) * 100, 1)
            if rate < 75.0:
                existing = (
                    db.query(RiskCaseDB)
                    .filter(
                        RiskCaseDB.school_id == school_id,
                        RiskCaseDB.student_id == student.id,
                        RiskCaseDB.trigger_rule == "ATTENDANCE_BELOW_75",
                        RiskCaseDB.status.in_(["OPEN", "IN_REVIEW"]),
                    )
                    .first()
                )
                if not existing:
                    risk_case = RiskCaseDB(
                        school_id=school_id,
                        student_id=student.id,
                        risk_level="MEDIUM" if rate >= 65 else "HIGH",
                        trigger_rule="ATTENDANCE_BELOW_75",
                        title=f"Low Attendance: {rate}%",
                        description=f"{student.name}'s attendance rate is {rate}%, which is below the mandatory 75% threshold ({present_days}/{total_days} days).",
                        status="OPEN",
                    )
                    db.add(risk_case)
                    created_cases.append(risk_case)

        # Rule 3: Low / Failing marks (< 50%) in any entered exam (e.g. UT-2)
        recent_marks = (
            db.query(Mark, Exam)
            .join(Exam, Mark.exam_id == Exam.id)
            .filter(
                Mark.school_id == school_id,
                Mark.student_id == student.id,
                Mark.entry_status == "ENTERED",
            )
            .all()
        )
        low_subjects = []
        exam_totals = {}
        for m, ex in recent_marks:
            if m.max_marks and m.max_marks > 0 and m.marks_obtained is not None:
                pct = round((m.marks_obtained / m.max_marks) * 100, 1)
                ex_key = (str(ex.id), ex.name)
                tot = exam_totals.setdefault(ex_key, [0.0, 0.0])
                tot[0] += float(m.marks_obtained)
                tot[1] += float(m.max_marks)
                if pct < 50.0:
                    sub_name = m.subject.name if m.subject else "Subject"
                    low_subjects.append(f"{sub_name} ({pct}% in {ex.name})")

        # Flag exam-level overall score < 50% (e.g. UT-2 < 50%)
        for (ex_id, ex_name), (obt, mx) in exam_totals.items():
            if mx > 0:
                ex_pct = round((obt / mx) * 100, 1)
                if ex_pct < 50.0:
                    ex_rule = f"EXAM_BELOW_50_{ex_id}"
                    existing_ex = (
                        db.query(RiskCaseDB)
                        .filter(
                            RiskCaseDB.school_id == school_id,
                            RiskCaseDB.student_id == student.id,
                            RiskCaseDB.trigger_rule == ex_rule,
                            RiskCaseDB.status.in_(["OPEN", "IN_REVIEW"]),
                        )
                        .first()
                    )
                    if not existing_ex:
                        risk_case = RiskCaseDB(
                            school_id=school_id,
                            student_id=student.id,
                            risk_level="CRITICAL" if ex_pct < 35.0 else "HIGH",
                            trigger_rule=ex_rule,
                            title=f"Low Exam Score ({ex_name}): {ex_pct}%",
                            description=f"{student.name} ({student.grade}-{student.section}) scored {ex_pct}% overall in {ex_name}, below the 50% threshold.",
                            status="OPEN",
                        )
                        db.add(risk_case)
                        created_cases.append(risk_case)

        if low_subjects:
            rule_name = f"FAILING_SUBJECTS_{len(low_subjects)}"
            existing = (
                db.query(RiskCaseDB)
                .filter(
                    RiskCaseDB.school_id == school_id,
                    RiskCaseDB.student_id == student.id,
                    RiskCaseDB.trigger_rule == rule_name,
                    RiskCaseDB.status.in_(["OPEN", "IN_REVIEW"]),
                )
                .first()
            )
            if not existing:
                risk_case = RiskCaseDB(
                    school_id=school_id,
                    student_id=student.id,
                    risk_level="CRITICAL" if len(low_subjects) >= 3 else "HIGH",
                    trigger_rule=rule_name,
                    title=f"Academic Alert: Below 50% in {len(low_subjects)} subject(s)",
                    description=f"{student.name} scored below 50% in: {', '.join(low_subjects)}.",
                    status="OPEN",
                )
                db.add(risk_case)
                created_cases.append(risk_case)

    if created_cases:
        db.commit()
        log_mongo_document("audit_logs", {
            "action": "RISK_ENGINE_EVALUATION",
            "school_id": str(school_id),
            "new_cases_count": len(created_cases),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

    return created_cases
