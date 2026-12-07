"""
Timetable API — Weekly Class Schedule builder and daily roster viewer.
SECURED: All school_id values come from JWT user context, never from client.
"""
from __future__ import annotations
import io
import os
import re
import json
import uuid
import logging
from pathlib import Path
from datetime import date, datetime, timezone
from typing import Optional, List, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File, Form
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from sqlalchemy import func
from db.session import get_db
from models.timetable_db import TimetableSlotDB
from models.timetable_version_db import TimetableVersionDB
from models.timetable_substitution_db import TimetableSubstitutionDB
from models.leave_request_db import LeaveRequestDB
from models.subject import Subject
from models.user_db import UserDB
from models.school import SchoolDB
from models.teacher_assignment_db import TeacherAssignmentDB
from auth.dependencies import get_current_user, require_role
from services.timetable_parser import extract_and_match_timetable, match_subject_against_curriculum, DAY_NAMES

logger = logging.getLogger("api.timetable")
router = APIRouter(prefix="/timetable", tags=["Class Timetable"])


def _require_admin_or_class_teacher(db: Session, user, grade: str, section: str) -> None:
    """Allow Admin/SuperAdmin for any class, or an active ClassTeacher for their assigned (grade, section) only."""
    role = getattr(user, "role", None)
    if role in ("Admin", "SuperAdmin"):
        return
    norm_grade = str(grade or "").strip()
    norm_section = str(section or "A").strip().upper()
    if not norm_grade:
        raise HTTPException(status_code=400, detail="grade is required")
    assignment = db.query(TeacherAssignmentDB).filter(
        TeacherAssignmentDB.school_id == user.school_id,
        TeacherAssignmentDB.teacher_user_id == user.id,
        func.upper(func.trim(TeacherAssignmentDB.grade)) == norm_grade.upper(),
        func.upper(func.trim(TeacherAssignmentDB.section)) == norm_section,
        TeacherAssignmentDB.role_type == "ClassTeacher",
        TeacherAssignmentDB.is_active == True,
    ).first()
    if not assignment:
        raise HTTPException(
            status_code=403,
            detail=f"Only Admins or the assigned Class Teacher for Class {norm_grade}-{norm_section} can manage this timetable.",
        )


DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]


UPLOAD_TIMETABLE_DIR = Path(__file__).resolve().parent.parent / "static" / "uploads" / "timetables"


def _time_to_minutes(t: str) -> Optional[int]:
    if not t or not re.match(r"^\d{2}:\d{2}$", t.strip()):
        return None
    hh, mm = map(int, t.strip().split(":"))
    if hh > 23 or mm > 59:
        return None
    return hh * 60 + mm


def _validate_timetable_slots(
    db: Session,
    school_id,
    academic_year: str,
    grade: str,
    section: str,
    slots: List[dict],
) -> Dict[str, Any]:
    """
    Validate timetable slots for day/time validity, overlaps, duplicate periods,
    curriculum subject validity, teacher assignment compatibility, and teacher conflicts.
    """
    errors: List[dict] = []
    warnings: List[dict] = []

    if not slots:
        errors.append({"field": "slots", "reason": "At least one timetable period is required."})
        return {"valid": False, "errors": errors, "warnings": warnings}

    school_subjects = {
        str(s.id): s
        for s in db.query(Subject).filter(Subject.school_id == school_id, Subject.is_active == True).all()
    }
    school_teachers = {
        str(t.id): t
        for t in db.query(UserDB).filter(
            UserDB.school_id == school_id,
            UserDB.is_active == True,
            UserDB.deleted_at.is_(None),
        ).all()
    }
    # Preload active teacher assignments for compatibility checks
    assign_rows = db.query(TeacherAssignmentDB).filter(
        TeacherAssignmentDB.school_id == school_id,
        TeacherAssignmentDB.academic_year == academic_year,
        TeacherAssignmentDB.is_active == True,
    ).all()
    assigns_by_teacher: Dict[str, List[TeacherAssignmentDB]] = {}
    for a in assign_rows:
        assigns_by_teacher.setdefault(str(a.teacher_user_id), []).append(a)

    # Preload OTHER class timetables in this school & academic year for teacher conflict detection
    other_slots = db.query(TimetableSlotDB).filter(
        TimetableSlotDB.school_id == school_id,
        TimetableSlotDB.academic_year == academic_year,
        TimetableSlotDB.teacher_id.isnot(None),
        ~((TimetableSlotDB.grade == grade) & (TimetableSlotDB.section == section)),
    ).all()

    seen_day_period: set[tuple[int, int]] = set()
    day_ranges: Dict[int, List[tuple[int, int, int]]] = {}

    for idx, s in enumerate(slots):
        dow = s.get("day_of_week")
        try:
            dow_int = int(dow)
        except Exception:
            errors.append({"index": idx, "field": "day_of_week", "reason": f"Invalid day_of_week '{dow}'"})
            continue
        if dow_int < 0 or dow_int > 5:
            errors.append({"index": idx, "field": "day_of_week", "reason": f"day_of_week must be 0..5, got {dow_int}"})
            continue

        st_type = (s.get("slot_type") or "CLASS").upper()
        is_break_slot = st_type in ("BREAK", "LUNCH", "ASSEMBLY")

        try:
            p_num = int(s.get("period_number", 0))
        except Exception:
            p_num = 0
        if is_break_slot:
            if p_num > 12:
                errors.append({"index": idx, "day": DAY_NAMES[dow_int], "field": "period_number", "reason": f"Invalid break period_number '{s.get('period_number')}'"})
                continue
        elif p_num < 1 or p_num > 12:
            errors.append({"index": idx, "day": DAY_NAMES[dow_int], "field": "period_number", "reason": f"Invalid teaching period_number '{s.get('period_number')}'"})
            continue

        dp_key = (dow_int, p_num)
        if dp_key in seen_day_period:
            errors.append({"index": idx, "day": DAY_NAMES[dow_int], "period": p_num, "field": "period_number", "reason": f"Duplicate period {p_num} on {DAY_NAMES[dow_int]}"})
        else:
            seen_day_period.add(dp_key)

        st_str = (s.get("start_time") or "").strip()
        en_str = (s.get("end_time") or "").strip()
        st_min = _time_to_minutes(st_str)
        en_min = _time_to_minutes(en_str)
        if st_min is None or en_min is None:
            errors.append({"index": idx, "day": DAY_NAMES[dow_int], "period": p_num, "field": "time", "reason": f"Valid HH:MM start_time and end_time required on {DAY_NAMES[dow_int]} P{p_num}"})
        elif st_min >= en_min:
            errors.append({"index": idx, "day": DAY_NAMES[dow_int], "period": p_num, "field": "time", "reason": f"start_time ({st_str}) must be before end_time ({en_str}) on {DAY_NAMES[dow_int]} P{p_num}"})
        else:
            for prev_st, prev_en, prev_p in day_ranges.get(dow_int, []):
                if st_min < prev_en and en_min > prev_st:
                    errors.append({
                        "index": idx, "day": DAY_NAMES[dow_int], "period": p_num, "field": "time",
                        "reason": f"Overlapping time {st_str}-{en_str} on {DAY_NAMES[dow_int]} P{p_num} conflicts with P{prev_p}",
                    })
                    break
            day_ranges.setdefault(dow_int, []).append((st_min, en_min, p_num))

        st_type = (s.get("slot_type") or "CLASS").upper()
        if st_type in ("BREAK", "LUNCH", "ASSEMBLY"):
            # Break periods do not require a curriculum subject or teacher
            continue

        if s.get("not_applicable"):
            errors.append({
                "index": idx, "day": DAY_NAMES[dow_int], "period": p_num, "field": "subject_id",
                "reason": f"Subject '{s.get('subject_name') or ''}' is not applicable to Class {grade}",
            })
            continue

        sub_id = str(s.get("subject_id") or "").strip()
        if not sub_id or sub_id not in school_subjects:
            errors.append({
                "index": idx, "day": DAY_NAMES[dow_int], "period": p_num, "field": "subject_id",
                "reason": f"Unmatched or invalid curriculum subject '{s.get('subject_name') or ''}' on {DAY_NAMES[dow_int]} P{p_num}",
            })
        else:
            subj_obj = school_subjects[sub_id]
            s_grades = [g.strip().upper() for g in subj_obj.get_applicable_grades()]
            if s_grades and str(grade).strip().upper() not in s_grades:
                errors.append({
                    "index": idx, "day": DAY_NAMES[dow_int], "period": p_num, "field": "subject_id",
                    "reason": f"Subject '{subj_obj.name}' is not applicable to Class {grade}",
                })

        t_id = str(s.get("teacher_id") or "").strip()
        if t_id:
            if t_id not in school_teachers:
                errors.append({"index": idx, "day": DAY_NAMES[dow_int], "period": p_num, "field": "teacher_id", "reason": f"Teacher not found in your school on {DAY_NAMES[dow_int]} P{p_num}"})
            else:
                # Check teacher schedule conflicts against other classes
                if st_min is not None and en_min is not None:
                    for os_slot in other_slots:
                        if os_slot.day_of_week == dow_int and str(os_slot.teacher_id) == t_id:
                            o_st = _time_to_minutes(os_slot.start_time)
                            o_en = _time_to_minutes(os_slot.end_time)
                            if o_st is not None and o_en is not None and st_min < o_en and en_min > o_st:
                                errors.append({
                                    "index": idx, "day": DAY_NAMES[dow_int], "period": p_num, "field": "teacher_id",
                                    "reason": f"Teacher conflict: {school_teachers[t_id].full_name} is already scheduled in Class {os_slot.grade}-{os_slot.section} ({os_slot.start_time}-{os_slot.end_time}) on {DAY_NAMES[dow_int]}",
                                })
                                break

                # Compatibility warning/check against TeacherAssignmentDB
                t_assigns = assigns_by_teacher.get(t_id, [])
                if t_assigns:
                    compatible = any(
                        str(a.grade).upper() == str(grade).upper()
                        and str(a.section).upper() == str(section).upper()
                        and (a.subject_id is None or str(a.subject_id) == sub_id)
                        for a in t_assigns
                    )
                    if not compatible:
                        warnings.append({
                            "index": idx, "day": DAY_NAMES[dow_int], "period": p_num, "field": "teacher_id",
                            "reason": f"{school_teachers[t_id].full_name} has no matching assignment for Class {grade}-{section} subject",
                        })

    return {"valid": len(errors) == 0, "errors": errors, "warnings": warnings}


def _time_to_minutes(time_str: Optional[str], fallback_period: int = 0) -> tuple:
    """Converts 'HH:MM' / 'H:MM AM/PM' to minutes since midnight for chronological sorting."""
    raw = (time_str or "").strip().upper()
    if raw:
        # Handle "08:30 - 09:15" by taking start part
        start_part = raw.split("-")[0].strip()
        m = re.match(r"^(\d{1,2}):(\d{2})(?:\s*(AM|PM))?$", start_part)
        if m:
            hr = int(m.group(1))
            mn = int(m.group(2))
            mer = m.group(3)
            if mer == "PM" and hr < 12:
                hr += 12
            elif mer == "AM" and hr == 12:
                hr = 0
            elif not mer and 1 <= hr <= 6:
                # School afternoon hours like 1:00..5:00 without AM/PM sort after 12:00
                hr += 12
            return (hr * 60 + mn, fallback_period)
    return (24 * 60 + fallback_period, fallback_period)


def _slot_display_name(subject: Optional[Subject], slot_type: Optional[str]) -> str:
    if subject:
        return subject.name
    st = (slot_type or "CLASS").upper()
    if st == "LUNCH":
        return "Lunch Break"
    if st == "BREAK":
        return "Recess / Break"
    if st == "ASSEMBLY":
        return "Morning Assembly"
    return "Free Period"


@router.get("/class")
def get_class_timetable(
    grade: str = "10",
    section: str = "A",
    academic_year: str = "2025-26",
    school_id: Optional[str] = Query(None),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Returns weekly master grid for a specific grade and section (tenant-isolated)."""
    if (user.role or "").lower() != "superadmin":
        if school_id and str(school_id) != str(user.school_id):
            raise HTTPException(status_code=403, detail="Cross-school timetable access denied")
        eff_school_id = str(user.school_id)
    else:
        eff_school_id = school_id or str(user.school_id)

    slots = db.query(TimetableSlotDB).filter(
        TimetableSlotDB.school_id == eff_school_id,
        TimetableSlotDB.grade == grade,
        TimetableSlotDB.section == section,
        TimetableSlotDB.academic_year == academic_year
    ).order_by(TimetableSlotDB.day_of_week.asc(), TimetableSlotDB.period_number.asc()).all()

    schedule = {day: [] for day in DAY_NAMES}

    for s in slots:
        day_name = DAY_NAMES[s.day_of_week] if 0 <= s.day_of_week < len(DAY_NAMES) else "Monday"
        subject = db.query(Subject).filter(Subject.id == s.subject_id).first() if s.subject_id else None
        teacher = db.query(UserDB).filter(UserDB.id == s.teacher_id).first() if s.teacher_id else None

        schedule[day_name].append({
            "id": str(s.id),
            "period_number": s.period_number,
            "start_time": s.start_time,
            "end_time": s.end_time,
            "subject_id": str(s.subject_id) if s.subject_id else None,
            "subject_name": _slot_display_name(subject, s.slot_type),
            "teacher_id": str(s.teacher_id) if s.teacher_id else None,
            "teacher_name": teacher.full_name if teacher else "",
            "room_number": s.room_number or "",
            "slot_type": s.slot_type,
        })

    for day_name in schedule:
        schedule[day_name].sort(key=lambda item: _time_to_minutes(item.get("start_time"), item.get("period_number", 0)))

    return {
        "grade": grade,
        "section": section,
        "academic_year": academic_year,
        "schedule": schedule
    }


@router.post("/slots")
def upsert_timetable_slot(
    payload: dict,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher"])),
    db: Session = Depends(get_db),
):
    """Creates or updates a single period slot in the timetable."""
    school_id = str(user.school_id)  # SECURE: from JWT
    grade = payload.get("grade")
    section = (payload.get("section") or "A").upper()
    day_of_week = int(payload.get("day_of_week", 0))
    period_number = int(payload.get("period_number", 1))
    start_time = payload.get("start_time", "08:30")
    end_time = payload.get("end_time", "09:15")
    slot_type = (payload.get("slot_type") or "CLASS").upper()
    subject_id = None if slot_type != "CLASS" else (payload.get("subject_id") or None)
    teacher_id = None if slot_type != "CLASS" else (payload.get("teacher_id") or None)
    room_number = payload.get("room_number") or None
    academic_year = payload.get("academic_year", "2025-26")

    if not grade:
        raise HTTPException(status_code=400, detail="grade is required")
    _require_admin_or_class_teacher(db, user, grade, section)

    existing = db.query(TimetableSlotDB).filter(
        TimetableSlotDB.school_id == school_id,
        TimetableSlotDB.grade == grade,
        TimetableSlotDB.section == section,
        TimetableSlotDB.day_of_week == day_of_week,
        TimetableSlotDB.period_number == period_number,
    ).first()

    if existing:
        existing.start_time = start_time
        existing.end_time = end_time
        existing.subject_id = subject_id
        existing.teacher_id = teacher_id
        existing.room_number = room_number
        existing.slot_type = slot_type
        existing.academic_year = academic_year
        slot = existing
    else:
        slot = TimetableSlotDB(
            school_id=school_id,
            academic_year=academic_year,
            grade=grade,
            section=section,
            day_of_week=day_of_week,
            period_number=period_number,
            start_time=start_time,
            end_time=end_time,
            subject_id=subject_id,
            teacher_id=teacher_id,
            room_number=room_number,
            slot_type=slot_type,
        )
        db.add(slot)

    db.commit()
    db.refresh(slot)
    try:
        from services.websocket_manager import manager
        manager.emit_school_data_updated(school_id, "timetable", {"grade": grade, "section": section})
    except Exception:
        pass
    return {"status": "ok", "id": str(slot.id), "message": "Timetable slot saved successfully"}


@router.put("/slots/{slot_id}")
def update_timetable_slot(
    slot_id: str,
    payload: dict,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher"])),
    db: Session = Depends(get_db),
):
    """Update a timetable slot."""
    slot = db.query(TimetableSlotDB).filter(TimetableSlotDB.id == slot_id).first()
    if not slot:
        raise HTTPException(status_code=404, detail="Timetable slot not found")

    if (getattr(user, "role", "") or "").strip().lower() != "superadmin" and str(slot.school_id) != str(user.school_id):
        raise HTTPException(status_code=403, detail="Access denied")
    _require_admin_or_class_teacher(db, user, slot.grade, slot.section)

    if "subject_id" in payload:
        slot.subject_id = payload["subject_id"] or None
    if "teacher_id" in payload:
        slot.teacher_id = payload["teacher_id"] or None
    if "room_number" in payload:
        slot.room_number = payload["room_number"]
    if "slot_type" in payload:
        slot.slot_type = payload["slot_type"]
    if "start_time" in payload:
        slot.start_time = payload["start_time"]
    if "end_time" in payload:
        slot.end_time = payload["end_time"]

    db.commit()
    return {"status": "ok", "message": "Timetable slot updated"}


@router.delete("/slots/{slot_id}")
def delete_timetable_slot(
    slot_id: str,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher"])),
    db: Session = Depends(get_db),
):
    """Delete a timetable slot."""
    slot = db.query(TimetableSlotDB).filter(TimetableSlotDB.id == slot_id).first()
    if not slot:
        raise HTTPException(status_code=404, detail="Timetable slot not found")

    if (getattr(user, "role", "") or "").strip().lower() != "superadmin" and str(slot.school_id) != str(user.school_id):
        raise HTTPException(status_code=403, detail="Access denied")
    _require_admin_or_class_teacher(db, user, slot.grade, slot.section)

    db.delete(slot)
    db.commit()
    return {"status": "ok", "message": "Timetable slot deleted"}


@router.get("/today")
def get_today_schedule(
    grade: str = "10",
    section: str = "A",
    school_id: Optional[str] = Query(None),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Returns today's specific periods for instant display on Teacher PWA or Parent Portal (tenant-isolated)."""
    if (user.role or "").lower() != "superadmin":
        if school_id and str(school_id) != str(user.school_id):
            raise HTTPException(status_code=403, detail="Cross-school timetable access denied")
        eff_school_id = str(user.school_id)
    else:
        eff_school_id = school_id or str(user.school_id)
    today_weekday = date.today().weekday()
    if today_weekday > 5:
        return {"is_sunday": True, "periods": []}

    slots = db.query(TimetableSlotDB).filter(
        TimetableSlotDB.school_id == eff_school_id,
        TimetableSlotDB.grade == grade,
        TimetableSlotDB.section == section,
        TimetableSlotDB.day_of_week == today_weekday,
    ).order_by(TimetableSlotDB.period_number.asc()).all()

    today_date = date.today()
    subs_today = db.query(TimetableSubstitutionDB).filter(
        TimetableSubstitutionDB.school_id == eff_school_id,
        TimetableSubstitutionDB.substitution_date == today_date,
        TimetableSubstitutionDB.status == "ASSIGNED",
    ).all()
    sub_by_slot_id = {str(sub.timetable_slot_id): sub for sub in subs_today}

    periods = []
    for s in slots:
        subject = db.query(Subject).filter(Subject.id == s.subject_id).first() if s.subject_id else None
        teacher = db.query(UserDB).filter(UserDB.id == s.teacher_id).first() if s.teacher_id else None
        sub = sub_by_slot_id.get(str(s.id))
        sub_teacher = None
        if sub and sub.substitute_teacher_id:
            sub_teacher = db.query(UserDB).filter(UserDB.id == sub.substitute_teacher_id).first()
        periods.append({
            "period": s.period_number,
            "start_time": s.start_time,
            "end_time": s.end_time,
            "time": f"{s.start_time} - {s.end_time}",
            "subject": _slot_display_name(subject, s.slot_type),
            "teacher": (f"{sub_teacher.full_name} (Sub)" if sub_teacher else (teacher.full_name if teacher else "")),
            "is_substituted": bool(sub_teacher),
            "room": s.room_number or "",
            "type": s.slot_type,
        })

    periods.sort(key=lambda item: _time_to_minutes(item.get("start_time"), item.get("period", 0)))

    return {
        "day": DAY_NAMES[today_weekday],
        "is_sunday": False,
        "grade": grade,
        "section": section,
        "periods": periods
    }


@router.get("/my-lectures")
def get_my_teacher_lectures(
    current_user: UserDB = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Returns the authenticated teacher's assigned classes, today's lectures, and weekly schedule.
    """
    school_id = current_user.school_id
    if not school_id:
        raise HTTPException(status_code=400, detail="User is not affiliated with any school")

    # Fetch teacher's active class & subject assignments for current academic year
    sch = db.query(SchoolDB).filter(SchoolDB.id == school_id).first()
    ay = (sch.academic_year if sch and sch.academic_year else "2025-26").strip()

    assignments = db.query(TeacherAssignmentDB).filter(
        TeacherAssignmentDB.teacher_user_id == current_user.id,
        TeacherAssignmentDB.school_id == school_id,
        TeacherAssignmentDB.academic_year == ay,
        TeacherAssignmentDB.is_active == True,
    ).all()

    assigned_classes = []
    for a in assignments:
        subj = db.query(Subject).filter(Subject.id == a.subject_id).first() if a.subject_id else None
        assigned_classes.append({
            "id": str(a.id),
            "grade": a.grade,
            "section": a.section,
            "role_type": a.role_type,
            "subject_id": str(a.subject_id) if a.subject_id else None,
            "subject_name": subj.name if subj else None,
        })

    # Find timetable slots specifically for this teacher in current academic year
    slots = db.query(TimetableSlotDB).filter(
        TimetableSlotDB.school_id == school_id,
        TimetableSlotDB.academic_year == ay,
        TimetableSlotDB.teacher_id == current_user.id,
    ).order_by(TimetableSlotDB.day_of_week.asc(), TimetableSlotDB.period_number.asc()).all()

    # Fallback only to exact (grade, section) of active ClassTeacher assignments if no explicit teacher_id slots exist
    if not slots and assigned_classes:
        lead_pairs = {(a["grade"], a["section"]) for a in assigned_classes if a["role_type"] == "ClassTeacher"}
        if lead_pairs:
            all_ay_slots = db.query(TimetableSlotDB).filter(
                TimetableSlotDB.school_id == school_id,
                TimetableSlotDB.academic_year == ay,
            ).order_by(TimetableSlotDB.day_of_week.asc(), TimetableSlotDB.period_number.asc()).all()
            slots = [s for s in all_ay_slots if (s.grade, s.section) in lead_pairs]

    today_weekday = date.today().weekday()
    today_lectures = []
    weekly_schedule = {day: [] for day in DAY_NAMES}

    for s in slots:
        day_name = DAY_NAMES[s.day_of_week] if 0 <= s.day_of_week < len(DAY_NAMES) else "Monday"
        subject = db.query(Subject).filter(Subject.id == s.subject_id).first() if s.subject_id else None

        lecture_item = {
            "id": str(s.id),
            "grade": s.grade,
            "section": s.section,
            "period": s.period_number,
            "time": f"{s.start_time} - {s.end_time}",
            "subject": _slot_display_name(subject, s.slot_type),
            "room": s.room_number or "",
            "type": s.slot_type,
        }

        weekly_schedule[day_name].append(lecture_item)

        if s.day_of_week == today_weekday:
            today_lectures.append(lecture_item)

    # Include school-wide BREAK / LUNCH / ASSEMBLY slots on days where teacher has periods (deduplicated)
    break_slots = db.query(TimetableSlotDB).filter(
        TimetableSlotDB.school_id == school_id,
        TimetableSlotDB.academic_year == ay,
        TimetableSlotDB.slot_type.in_(["BREAK", "LUNCH", "ASSEMBLY"]),
    ).order_by(TimetableSlotDB.day_of_week.asc(), TimetableSlotDB.period_number.asc()).all()

    seen_breaks = {(s.day_of_week, s.period_number) for s in slots if s.slot_type != "CLASS"}
    for bs in break_slots:
        key = (bs.day_of_week, bs.period_number)
        if key in seen_breaks:
            continue
        day_name = DAY_NAMES[bs.day_of_week] if 0 <= bs.day_of_week < len(DAY_NAMES) else "Monday"
        if not weekly_schedule.get(day_name):
            continue
        seen_breaks.add(key)
        b_item = {
            "id": str(bs.id),
            "grade": bs.grade,
            "section": bs.section,
            "period": bs.period_number,
            "time": f"{bs.start_time} - {bs.end_time}",
            "subject": _slot_display_name(None, bs.slot_type),
            "room": bs.room_number or "",
            "type": bs.slot_type,
        }
        weekly_schedule[day_name].append(b_item)
        if bs.day_of_week == today_weekday:
            today_lectures.append(b_item)

    for day_name in weekly_schedule:
        weekly_schedule[day_name].sort(key=lambda x: _time_to_minutes(x.get("time"), x.get("period", 0)))

    # Overlay today's AI substitute allocations:
    # 1) Mark teacher's own periods if covered by someone else (teacher is on leave)
    # 2) Add periods where current_user is assigned as substitute teacher
    today_date = date.today()
    subs_today = db.query(TimetableSubstitutionDB).filter(
        TimetableSubstitutionDB.school_id == school_id,
        TimetableSubstitutionDB.substitution_date == today_date,
        TimetableSubstitutionDB.status == "ASSIGNED",
    ).all()
    sub_by_slot_id = {str(sub.timetable_slot_id): sub for sub in subs_today}
    for lec in today_lectures:
        sub = sub_by_slot_id.get(lec["id"])
        if sub and sub.substitute_teacher_id:
            st = db.query(UserDB).filter(UserDB.id == sub.substitute_teacher_id).first()
            lec["substituted_by"] = st.full_name if st else "Substitute Assigned"
            lec["substitution_reason"] = sub.reason

    existing_lec_ids = {lec["id"] for lec in today_lectures}
    for sub in subs_today:
        if sub.substitute_teacher_id and str(sub.substitute_teacher_id) == str(current_user.id):
            if str(sub.timetable_slot_id) not in existing_lec_ids:
                subj = db.query(Subject).filter(Subject.id == sub.subject_id).first() if sub.subject_id else None
                abs_t = db.query(UserDB).filter(UserDB.id == sub.absent_teacher_id).first() if sub.absent_teacher_id else None
                today_lectures.append({
                    "id": str(sub.timetable_slot_id),
                    "grade": sub.grade,
                    "section": sub.section,
                    "period": sub.period_number,
                    "time": f"{sub.start_time} - {sub.end_time}",
                    "subject": subj.name if subj else "Substitute Period",
                    "room": "",
                    "type": "CLASS",
                    "is_substitute": True,
                    "replacing_teacher": abs_t.full_name if abs_t else "Absent Teacher",
                    "substitution_reason": sub.reason,
                })

    today_lectures.sort(key=lambda x: _time_to_minutes(x.get("time"), x.get("period", 0)))

    return {
        "teacher_name": current_user.full_name,
        "teacher_email": current_user.email,
        "assigned_classes": assigned_classes,
        "is_class_teacher": any(a["role_type"] == "ClassTeacher" for a in assigned_classes),
        "today_lectures": today_lectures,
        "weekly_schedule": weekly_schedule,
        "day_name": DAY_NAMES[today_weekday] if today_weekday < len(DAY_NAMES) else "Sunday",
        "is_sunday": today_weekday > 5,
    }


# ── PDF / Image / Document Timetable Ingestion, Draft & Publication ─────────────
@router.post("/ai-parse-document")
async def ai_parse_timetable_document(
    file: UploadFile = File(...),
    grade: str = Form("10"),
    section: str = Form("A"),
    academic_year: str = Form("2025-26"),
    auto_save: bool = Form(False),  # Retained for API compatibility; never auto-publishes unreviewed docs
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher"])),
    db: Session = Depends(get_db),
):
    """
    Parses a text-based PDF, scanned PDF, PNG, JPG/JPEG, or CSV timetable document.
    Retains the original uploaded document, creates a DRAFT version, matches curriculum aliases,
    and returns structured validation results for editable preview before publication.
    """
    school_id = user.school_id
    if not school_id:
        raise HTTPException(status_code=400, detail="School ID required in user context")

    section = (section or "A").strip().upper()
    grade = str(grade or "10").strip()
    academic_year = str(academic_year or "2025-26").strip()
    _require_admin_or_class_teacher(db, user, grade, section)

    orig_filename = os.path.basename(file.filename or "timetable_upload")
    filename_low = orig_filename.lower()
    allowed_exts = [".pdf", ".png", ".jpg", ".jpeg", ".csv", ".txt"]
    if not any(filename_low.endswith(ext) for ext in allowed_exts):
        raise HTTPException(
            status_code=400,
            detail="Unsupported file format. Please upload a PDF (.pdf), PNG (.png), JPG (.jpg/.jpeg), or CSV (.csv).",
        )

    content_bytes = await file.read()
    if not content_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")

    # Retain original uploaded document in school-scoped folder
    school_dir = UPLOAD_TIMETABLE_DIR / str(school_id)
    school_dir.mkdir(parents=True, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", orig_filename)
    stored_path = school_dir / f"{uuid.uuid4().hex[:10]}_{safe_name}"
    stored_path.write_bytes(content_bytes)

    try:
        parsed_res = extract_and_match_timetable(
            db=db,
            school_id=school_id,
            content_bytes=content_bytes,
            filename=filename_low,
            grade=grade,
            section=section,
            academic_year=academic_year,
        )
    except ValueError as ve:
        raise HTTPException(status_code=422, detail=str(ve))
    except Exception as ex:
        logger.error(f"Unexpected timetable parse error: {ex}")
        raise HTTPException(status_code=422, detail=f"Could not parse timetable document: {str(ex)}")

    slots = parsed_res["slots"]
    validation = _validate_timetable_slots(db, school_id, academic_year, grade, section, slots)

    # Save as DRAFT version (never auto-publish unreviewed upload)
    max_ver = (
        db.query(func.max(TimetableVersionDB.version_number))
        .filter(
            TimetableVersionDB.school_id == school_id,
            TimetableVersionDB.academic_year == academic_year,
            TimetableVersionDB.grade == grade,
            TimetableVersionDB.section == section,
        )
        .scalar()
        or 0
    )
    draft_ver = TimetableVersionDB(
        school_id=school_id,
        academic_year=academic_year,
        grade=grade,
        section=section,
        version_number=int(max_ver) + 1,
        status="DRAFT",
        source_filename=orig_filename,
        source_file_path=str(stored_path),
        source_mime_type=file.content_type or "application/octet-stream",
        slots_json=json.dumps(slots),
        created_by=user.id,
    )
    db.add(draft_ver)
    db.commit()
    db.refresh(draft_ver)

    return {
        "status": "ok",
        "version_id": str(draft_ver.id),
        "version_number": draft_ver.version_number,
        "draft_status": draft_ver.status,
        "grade": grade,
        "section": section,
        "academic_year": academic_year,
        "detected_title": parsed_res["detected_title"],
        "extraction_method": parsed_res["extraction_method"],
        "detected_subjects": parsed_res["detected_subjects"],
        "matched_subjects": parsed_res["matched_subjects"],
        "unmatched_subjects": parsed_res["unmatched_subjects"],
        "inapplicable_subjects": parsed_res["inapplicable_subjects"],
        "new_subjects_to_register": parsed_res["new_subjects_to_register"],
        "applicability_updates_needed": parsed_res["applicability_updates_needed"],
        "subject_conflicts": parsed_res["subject_conflicts"],
        "teaching_periods_count": parsed_res["teaching_periods_count"],
        "breaks_count": parsed_res["breaks_count"],
        "validation": validation,
        "total_slots": len(slots),
        "auto_saved": False,
        "slots": slots,
        "message": f"Extracted {len(slots)} period(s) into Draft v{draft_ver.version_number} ({parsed_res['extraction_method']}). Review & validate before publishing.",
    }


@router.post("/validate")
def validate_timetable_preview(
    payload: dict,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher"])),
    db: Session = Depends(get_db),
):
    """Validate an edited weekly timetable before saving draft or publishing."""
    school_id = user.school_id
    grade = str(payload.get("grade") or "10").strip()
    section = str(payload.get("section") or "A").strip().upper()
    _require_admin_or_class_teacher(db, user, grade, section)
    academic_year = str(payload.get("academic_year") or "2025-26").strip()
    slots = payload.get("slots") or []
    return _validate_timetable_slots(db, school_id, academic_year, grade, section, slots)


@router.post("/drafts")
def save_timetable_draft(
    payload: dict,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher"])),
    db: Session = Depends(get_db),
):
    """Save or update an editable timetable draft without publishing to live Teacher/Parent views."""
    school_id = user.school_id
    grade = str(payload.get("grade") or "10").strip()
    section = str(payload.get("section") or "A").strip().upper()
    _require_admin_or_class_teacher(db, user, grade, section)
    academic_year = str(payload.get("academic_year") or "2025-26").strip()
    slots = payload.get("slots") or []
    version_id = payload.get("version_id")

    validation = _validate_timetable_slots(db, school_id, academic_year, grade, section, slots)

    draft = None
    if version_id:
        draft = db.query(TimetableVersionDB).filter(
            TimetableVersionDB.id == version_id,
            TimetableVersionDB.school_id == school_id,
            TimetableVersionDB.status == "DRAFT",
        ).first()

    if draft:
        draft.slots_json = json.dumps(slots)
        draft.updated_at = datetime.now(timezone.utc)
    else:
        max_ver = (
            db.query(func.max(TimetableVersionDB.version_number))
            .filter(
                TimetableVersionDB.school_id == school_id,
                TimetableVersionDB.academic_year == academic_year,
                TimetableVersionDB.grade == grade,
                TimetableVersionDB.section == section,
            )
            .scalar()
            or 0
        )
        draft = TimetableVersionDB(
            school_id=school_id,
            academic_year=academic_year,
            grade=grade,
            section=section,
            version_number=int(max_ver) + 1,
            status="DRAFT",
            slots_json=json.dumps(slots),
            created_by=user.id,
        )
        db.add(draft)

    db.commit()
    db.refresh(draft)
    return {
        "status": "ok",
        "version_id": str(draft.id),
        "version_number": draft.version_number,
        "draft_status": draft.status,
        "validation": validation,
        "message": f"Saved Draft v{draft.version_number} for Class {grade}-{section}.",
    }


@router.get("/versions")
def list_timetable_versions(
    grade: str = "10",
    section: str = "A",
    academic_year: str = "2025-26",
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    """List DRAFT, PUBLISHED, and ARCHIVED timetable versions for a class and academic year."""
    rows = (
        db.query(TimetableVersionDB)
        .filter(
            TimetableVersionDB.school_id == user.school_id,
            TimetableVersionDB.academic_year == academic_year,
            TimetableVersionDB.grade == grade,
            TimetableVersionDB.section == section.upper(),
        )
        .order_by(TimetableVersionDB.version_number.desc())
        .all()
    )
    return [
        {
            "id": str(v.id),
            "version_number": v.version_number,
            "status": v.status,
            "academic_year": v.academic_year,
            "grade": v.grade,
            "section": v.section,
            "source_filename": v.source_filename,
            "has_document": bool(v.source_file_path and os.path.exists(v.source_file_path)),
            "published_at": v.published_at.isoformat() if v.published_at else None,
            "created_at": v.created_at.isoformat() if v.created_at else None,
            "slots": json.loads(v.slots_json or "[]"),
        }
        for v in rows
    ]


@router.get("/versions/{version_id}/document")
def download_timetable_source_document(
    version_id: str,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher"])),
    db: Session = Depends(get_db),
):
    """Serve retained original uploaded timetable document (tenant-isolated)."""
    ver = db.query(TimetableVersionDB).filter(
        TimetableVersionDB.id == version_id,
        TimetableVersionDB.school_id == user.school_id,
    ).first()
    if ver:
        _require_admin_or_class_teacher(db, user, ver.grade, ver.section)
    if not ver or not ver.source_file_path or not os.path.exists(ver.source_file_path):
        raise HTTPException(status_code=404, detail="Source document not found")
    return FileResponse(
        path=ver.source_file_path,
        media_type=ver.source_mime_type or "application/octet-stream",
        filename=ver.source_filename or "timetable_document",
    )


def _publish_timetable_core(
    db: Session,
    user,
    grade: str,
    section: str,
    academic_year: str,
    slots: List[dict],
    version_id: Optional[str] = None,
    auto_register_subjects: bool = True,
    new_subjects: Optional[List[dict]] = None,
    approved_extend_subject_ids: Optional[List[str]] = None,
) -> dict:
    from models.curriculum_level_db import ensure_default_curriculum_levels
    from services.timetable_parser import generate_provisional_subject_code

    school_id = user.school_id
    grade = str(grade or "10").strip()
    section = str(section or "A").strip().upper()
    academic_year = str(academic_year or "2025-26").strip()
    _require_admin_or_class_teacher(db, user, grade, section)

    registered_subjects: List[dict] = []
    extended_subjects: List[dict] = []
    working_slots = [dict(s) for s in (slots or [])]

    try:
        # 1. Extend class applicability ONLY for subjects explicitly approved by Admin
        approved_ids = {str(x) for x in (approved_extend_subject_ids or []) if x}
        if approved_ids:
            to_extend = db.query(Subject).filter(
                Subject.school_id == school_id,
                Subject.id.in_(list(approved_ids)),
                Subject.is_active == True,
            ).all()
            for subj in to_extend:
                cur_grades = subj.get_applicable_grades()
                if str(grade).strip().upper() not in [g.strip().upper() for g in cur_grades]:
                    cur_grades.append(grade)
                    subj.applicable_grades_json = json.dumps(cur_grades)
                    subj.updated_at = datetime.now(timezone.utc)
                    extended_subjects.append({"id": str(subj.id), "name": subj.name, "code": subj.code})
            db.flush()
            # Bind approved slots that had existing_subject_id
            for ws in working_slots:
                if not ws.get("subject_id") and ws.get("existing_subject_id") in approved_ids:
                    ws["subject_id"] = ws["existing_subject_id"]
                    ws["not_applicable"] = False

        # 2. Auto-register missing curriculum subjects inside the same atomic transaction
        if auto_register_subjects:
            levels = ensure_default_curriculum_levels(db, school_id)
            grade_level_code = None
            for lvl in levels:
                if grade.upper() in [g.strip().upper() for g in lvl.get_grades()]:
                    grade_level_code = lvl.level_code
                    break

            existing_subjs = db.query(Subject).filter(Subject.school_id == school_id, Subject.is_active == True).all()
            subj_by_norm_name = {
                " ".join((s.name or "").strip().split()).lower(): s
                for s in existing_subjs
            }
            existing_codes_map = {
                (s.code or "").strip().upper(): s
                for s in existing_subjs if s.code
            }
            existing_codes_set = set(existing_codes_map.keys())

            # Index admin-edited subject overrides from preview
            edited_by_orig_name: Dict[str, dict] = {}
            for ns in (new_subjects or []):
                orig_k = " ".join((ns.get("original_name") or ns.get("name") or "").strip().split()).lower()
                if orig_k:
                    edited_by_orig_name[orig_k] = ns

            for ws in working_slots:
                st_type = (ws.get("slot_type") or "CLASS").upper()
                if st_type in ("BREAK", "LUNCH", "ASSEMBLY") or ws.get("subject_id") or ws.get("not_applicable") or ws.get("conflict"):
                    continue

                raw_name = " ".join((ws.get("subject_name") or "").strip().split())
                if not raw_name:
                    continue
                override = edited_by_orig_name.get(raw_name.lower(), {})
                target_name = " ".join((override.get("name") or raw_name).strip().split())
                target_code = (override.get("code") or ws.get("subject_code") or "").strip().upper()
                norm_target = target_name.lower()

                if norm_target in subj_by_norm_name:
                    existing_match = subj_by_norm_name[norm_target]
                    s_grades = [g.strip().upper() for g in existing_match.get_applicable_grades()]
                    if not s_grades or grade.upper() in s_grades:
                        ws["subject_id"] = str(existing_match.id)
                        ws["subject_name"] = existing_match.name
                    continue

                if target_code and target_code in existing_codes_map:
                    raise HTTPException(
                        status_code=409,
                        detail=f"Subject code '{target_code}' already belongs to '{existing_codes_map[target_code].name}'. Edit the subject code before importing.",
                    )

                final_code = target_code or generate_provisional_subject_code(target_name, existing_codes_set)
                new_subj = Subject(
                    school_id=school_id,
                    name=target_name,
                    code=final_code,
                    applicable_levels_json=json.dumps([grade_level_code]) if grade_level_code else None,
                    applicable_grades_json=json.dumps([grade]),
                    is_active=True,
                    creation_source="timetable_import",
                    review_status="pending_review",
                )
                db.add(new_subj)
                db.flush()
                subj_by_norm_name[norm_target] = new_subj
                existing_codes_map[final_code.upper()] = new_subj
                existing_codes_set.add(final_code.upper())
                ws["subject_id"] = str(new_subj.id)
                ws["subject_name"] = new_subj.name
                ws["subject_code"] = new_subj.code
                registered_subjects.append({
                    "id": str(new_subj.id),
                    "name": new_subj.name,
                    "code": new_subj.code,
                    "curriculum_level": grade_level_code,
                    "applicable_grade": grade,
                })

        # 3. Validate all slots (including newly registered subjects); rolls back on failure
        validation = _validate_timetable_slots(db, school_id, academic_year, grade, section, working_slots)
        if not validation["valid"]:
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "Timetable validation failed. Fix all errors before publishing.",
                    "errors": validation["errors"],
                },
            )

        # 4. Archive previous PUBLISHED versions for this school/year/class/section
        prev_published = db.query(TimetableVersionDB).filter(
            TimetableVersionDB.school_id == school_id,
            TimetableVersionDB.academic_year == academic_year,
            TimetableVersionDB.grade == grade,
            TimetableVersionDB.section == section,
            TimetableVersionDB.status == "PUBLISHED",
        ).all()
        for pv in prev_published:
            pv.status = "ARCHIVED"
            pv.updated_at = datetime.now(timezone.utc)

        # Update existing draft or create new PUBLISHED version
        pub_ver = None
        if version_id:
            pub_ver = db.query(TimetableVersionDB).filter(
                TimetableVersionDB.id == version_id,
                TimetableVersionDB.school_id == school_id,
            ).first()
        if pub_ver:
            pub_ver.status = "PUBLISHED"
            pub_ver.slots_json = json.dumps(working_slots)
            pub_ver.published_by = user.id
            pub_ver.published_at = datetime.now(timezone.utc)
            pub_ver.updated_at = datetime.now(timezone.utc)
        else:
            max_ver = (
                db.query(func.max(TimetableVersionDB.version_number))
                .filter(
                    TimetableVersionDB.school_id == school_id,
                    TimetableVersionDB.academic_year == academic_year,
                    TimetableVersionDB.grade == grade,
                    TimetableVersionDB.section == section,
                )
                .scalar()
                or 0
            )
            pub_ver = TimetableVersionDB(
                school_id=school_id,
                academic_year=academic_year,
                grade=grade,
                section=section,
                version_number=int(max_ver) + 1,
                status="PUBLISHED",
                slots_json=json.dumps(working_slots),
                created_by=user.id,
                published_by=user.id,
                published_at=datetime.now(timezone.utc),
            )
            db.add(pub_ver)

        # Replace active TimetableSlotDB rows idempotently (no duplicate slots on repeat uploads)
        db.query(TimetableSlotDB).filter(
            TimetableSlotDB.school_id == school_id,
            TimetableSlotDB.grade == grade,
            TimetableSlotDB.section == section,
        ).delete()
        db.flush()

        saved_count = 0
        for s in working_slots:
            st_type = (s.get("slot_type") or "CLASS").upper()
            is_brk = st_type in ("BREAK", "LUNCH", "ASSEMBLY")
            slot_obj = TimetableSlotDB(
                school_id=school_id,
                grade=grade,
                section=section,
                academic_year=academic_year,
                day_of_week=int(s.get("day_of_week", 0)),
                period_number=int(s.get("period_number", 1)),
                start_time=(s.get("start_time") or "").strip(),
                end_time=(s.get("end_time") or "").strip(),
                subject_id=None if is_brk else (s.get("subject_id") or None),
                teacher_id=None if is_brk else (s.get("teacher_id") or None),
                room_number=(s.get("room_number") or "").strip(),
                slot_type=st_type,
                updated_by=user.id,
            )
            db.add(slot_obj)
            saved_count += 1

        db.commit()
        db.refresh(pub_ver)
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Database publish failed: {str(e)}")

    return {
        "status": "ok",
        "version_id": str(pub_ver.id),
        "version_number": pub_ver.version_number,
        "grade": grade,
        "section": section,
        "academic_year": academic_year,
        "saved_count": saved_count,
        "registered_subjects": registered_subjects,
        "extended_subjects": extended_subjects,
        "warnings": validation["warnings"],
        "message": f"Published Timetable v{pub_ver.version_number} ({saved_count} periods) for Class {grade}-{section}!",
    }


@router.post("/publish")
def publish_timetable(
    payload: dict,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher"])),
    db: Session = Depends(get_db),
):
    """Validate and publish a timetable version to live Admin, Teacher, and Parent views."""
    return _publish_timetable_core(
        db=db,
        user=user,
        grade=payload.get("grade") or "10",
        section=payload.get("section") or "A",
        academic_year=payload.get("academic_year") or "2025-26",
        slots=payload.get("slots") or [],
        version_id=payload.get("version_id"),
        auto_register_subjects=bool(payload.get("auto_register_subjects", True)),
        new_subjects=payload.get("new_subjects"),
        approved_extend_subject_ids=payload.get("approved_extend_subject_ids"),
    )


@router.post("/bulk-apply-slots")
def bulk_apply_timetable_slots(
    payload: dict,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher"])),
    db: Session = Depends(get_db),
):
    """Backward-compatible alias that validates and publishes timetable slots."""
    return _publish_timetable_core(
        db=db,
        user=user,
        grade=payload.get("grade") or "10",
        section=payload.get("section") or "A",
        academic_year=payload.get("academic_year") or "2025-26",
        slots=payload.get("slots") or [],
        version_id=payload.get("version_id"),
        auto_register_subjects=bool(payload.get("auto_register_subjects", True)),
        new_subjects=payload.get("new_subjects"),
        approved_extend_subject_ids=payload.get("approved_extend_subject_ids"),
    )


# ── AI Teacher-Leave Substitute Management ────────────────────────────────────

@router.post("/substitutions/auto-allocate")
def auto_allocate_teacher_leave_substitutes(
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """
    Marks a teacher on leave for a specific date (optional) and automatically allocates
    their periods for that day to available substitute teachers using AI.
    """
    from services.substitute_service import auto_allocate_substitutes_for_teacher

    school_id = str(user.school_id)
    teacher_id = payload.get("teacher_id")
    date_str = payload.get("date") or date.today().isoformat()
    mark_on_leave = bool(payload.get("mark_on_leave", True))
    reason_text = payload.get("reason") or "Teacher on leave (Admin marked)"

    if not teacher_id:
        raise HTTPException(status_code=400, detail="teacher_id is required")

    try:
        target_date = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")

    teacher = db.query(UserDB).filter(UserDB.id == teacher_id, UserDB.school_id == school_id).first()
    if not teacher:
        raise HTTPException(status_code=404, detail="Teacher not found in your school")

    if mark_on_leave:
        existing_leave = db.query(LeaveRequestDB).filter(
            LeaveRequestDB.school_id == school_id,
            LeaveRequestDB.user_id == teacher.id,
            LeaveRequestDB.student_id.is_(None),
            LeaveRequestDB.status == "APPROVED",
            LeaveRequestDB.from_date <= target_date,
            LeaveRequestDB.to_date >= target_date,
        ).first()
        if not existing_leave:
            db.add(LeaveRequestDB(
                school_id=school_id,
                student_id=None,
                user_id=teacher.id,
                from_date=target_date,
                to_date=target_date,
                leave_type="CASUAL",
                reason=reason_text,
                status="APPROVED",
                reviewed_by=user.id,
                reviewed_at=datetime.now(timezone.utc),
                admin_remarks="Auto-approved via AI Substitute Manager",
            ))
            db.commit()

    result = auto_allocate_substitutes_for_teacher(
        db=db,
        school_id=school_id,
        absent_teacher_id=str(teacher.id),
        target_date=target_date,
        created_by=str(user.id),
        notify=True,
    )
    return {"status": "ok", **result}


@router.get("/substitutions")
def list_timetable_substitutions(
    date_str: Optional[str] = Query(None, alias="date"),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Lists AI-assigned substitute allocations for the school on a given date (defaults to today)."""
    school_id = str(user.school_id)
    try:
        target_date = datetime.strptime(date_str, "%Y-%m-%d").date() if date_str else date.today()
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")

    subs = db.query(TimetableSubstitutionDB).filter(
        TimetableSubstitutionDB.school_id == school_id,
        TimetableSubstitutionDB.substitution_date == target_date,
    ).order_by(TimetableSubstitutionDB.period_number.asc(), TimetableSubstitutionDB.grade.asc()).all()

    items = []
    for s in subs:
        subj = db.query(Subject).filter(Subject.id == s.subject_id).first() if s.subject_id else None
        abs_t = db.query(UserDB).filter(UserDB.id == s.absent_teacher_id).first() if s.absent_teacher_id else None
        sub_t = db.query(UserDB).filter(UserDB.id == s.substitute_teacher_id).first() if s.substitute_teacher_id else None
        items.append({
            "id": str(s.id),
            "date": s.substitution_date.isoformat(),
            "grade": s.grade,
            "section": s.section,
            "period_number": s.period_number,
            "time": f"{s.start_time} - {s.end_time}",
            "subject_name": subj.name if subj else "General Period",
            "absent_teacher_id": str(s.absent_teacher_id),
            "absent_teacher_name": abs_t.full_name if abs_t else "Unknown",
            "substitute_teacher_id": str(s.substitute_teacher_id) if s.substitute_teacher_id else None,
            "substitute_teacher_name": sub_t.full_name if sub_t else "Unassigned",
            "reason": s.reason or "",
            "assigned_by_ai": s.assigned_by_ai,
            "status": s.status,
        })
    return {"date": target_date.isoformat(), "substitutions": items}


@router.delete("/substitutions/{sub_id}")
def delete_timetable_substitution(
    sub_id: str,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    sub = db.query(TimetableSubstitutionDB).filter(
        TimetableSubstitutionDB.id == sub_id,
        TimetableSubstitutionDB.school_id == str(user.school_id),
    ).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Substitution record not found")
    db.delete(sub)
    db.commit()
    return {"status": "ok", "message": "Substitution removed"}

