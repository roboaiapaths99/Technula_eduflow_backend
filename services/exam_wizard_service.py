"""
Intelligent Examination Creation & Curriculum Resolution Service (Phase 6.3).
Resolves class-, section-, stream-, and elective-specific curriculum subjects,
suggests conflict-free working dates, and validates authoritative backend generation.
"""
from __future__ import annotations
from datetime import date, timedelta
from typing import List, Dict, Any, Optional, Tuple
from sqlalchemy.orm import Session

from models.subject import Subject
from models.student_db import StudentDB
from models.user_db import UserDB
from models.curriculum_level_db import CurriculumLevelDB
from models.teacher_assignment_db import TeacherAssignmentDB
from models.holiday_db import HolidayDB
from models.exam_paper_db import ExamPaperDB


def _build_level_grade_map(db: Session, school_id: str) -> Dict[str, set]:
    levels = db.query(CurriculumLevelDB).filter(CurriculumLevelDB.school_id == school_id).all()
    mp: Dict[str, set] = {}
    for lvl in levels:
        grades = {str(g).strip().upper() for g in lvl.get_grades() if str(g).strip()}
        mp[str(lvl.id).upper()] = grades
        if lvl.name:
            mp[lvl.name.strip().upper()] = grades
    return mp


def subject_applies_to_grade_section(
    subj: Subject,
    grade: str,
    section: str,
    level_grade_map: Dict[str, set],
    class_students: List[StudentDB],
) -> Tuple[bool, Optional[str]]:
    """
    Determine whether `subj` applies to `(grade, section)` in this school.
    Returns (applies: bool, note: Optional[str]).
    """
    if not subj.is_active:
        return False, None

    g_up = str(grade).strip().upper()
    s_up = str(section).strip().upper()

    app_grades = [str(g).strip().upper() for g in subj.get_applicable_grades() if str(g).strip()]
    app_levels = [str(l).strip().upper() for l in subj.get_applicable_levels() if str(l).strip()]
    app_sections = [str(s).strip().upper() for s in subj.get_applicable_sections() if str(s).strip()]
    app_streams = [str(st).strip().lower() for st in subj.get_applicable_streams() if str(st).strip()]

    if app_grades:
        if g_up not in app_grades:
            return False, None
    elif app_levels:
        matched_level = any(g_up in level_grade_map.get(lvl_key, set()) for lvl_key in app_levels)
        if not matched_level:
            return False, None

    if app_sections and s_up not in app_sections:
        return False, None

    if app_streams and class_students:
        streams_present = {str(st.stream).strip().lower() for st in class_students if st.stream}
        if streams_present and not any(st in streams_present for st in app_streams):
            return False, None

    note = None
    if (subj.subject_type or "core").strip().lower() == "elective":
        any_electives_configured = any(bool(st.get_elective_subject_ids()) for st in class_students)
        if class_students and not any_electives_configured:
            note = "Elective enrollment not configured yet for this class."
        elif class_students:
            enrolled = [st for st in class_students if str(subj.id) in st.get_elective_subject_ids()]
            if not enrolled:
                return False, None

    return True, note


def resolve_eligible_students_for_subject(
    db: Session,
    school_id: str,
    grade: str,
    section: str,
    subj: Optional[Subject],
) -> List[StudentDB]:
    """Return active students in (grade, section) eligible for `subj` (respecting streams & electives)."""
    students = (
        db.query(StudentDB)
        .filter(
            StudentDB.school_id == school_id,
            StudentDB.grade == grade,
            StudentDB.section == section,
            StudentDB.is_active == True,
        )
        .order_by(StudentDB.roll_no.asc(), StudentDB.name.asc())
        .all()
    )
    if not subj or not students:
        return students

    app_streams = [str(st).strip().lower() for st in subj.get_applicable_streams() if str(st).strip()]
    if app_streams:
        has_stream_data = any(bool(st.stream) for st in students)
        if has_stream_data:
            students = [st for st in students if (st.stream or "").strip().lower() in app_streams]

    if (subj.subject_type or "core").strip().lower() == "elective":
        has_elective_data = any(bool(st.get_elective_subject_ids()) for st in students)
        if has_elective_data:
            students = [st for st in students if str(subj.id) in st.get_elective_subject_ids()]

    return students


def resolve_curriculum_for_wizard(
    db: Session,
    school_id: str,
    academic_year: str,
    selected_grades: List[str],
    selected_sections: List[str],
) -> Dict[str, Any]:
    """
    Resolve all applicable curriculum subjects for the selected classes & sections,
    grouping into Common, Class-Specific, and Optional/Elective subjects, plus
    teacher assignment coverage and missing-curriculum warnings.
    """
    grades_clean = [str(g).strip() for g in selected_grades if str(g).strip()]
    sections_clean = [str(s).strip() for s in selected_sections if str(s).strip()] or ["A"]

    level_grade_map = _build_level_grade_map(db, school_id)
    all_subjects = (
        db.query(Subject)
        .filter(Subject.school_id == school_id, Subject.is_active == True)
        .order_by(Subject.sort_order.asc(), Subject.name.asc())
        .all()
    )

    # Determine valid (grade, section) pairs from actual student roster (or requested pairs if class has no students yet)
    stu_rows = (
        db.query(StudentDB)
        .filter(
            StudentDB.school_id == school_id,
            StudentDB.grade.in_(grades_clean) if grades_clean else True,
            StudentDB.is_active == True,
        )
        .all()
    )
    students_by_cs: Dict[Tuple[str, str], List[StudentDB]] = {}
    for st in stu_rows:
        g = str(st.grade).strip()
        sec = str(st.section).strip()
        if sec in sections_clean:
            students_by_cs.setdefault((g, sec), []).append(st)

    valid_pairs: List[Tuple[str, str]] = []
    for g in grades_clean:
        existing_secs = sorted({sec for (gr, sec) in students_by_cs.keys() if gr == g})
        target_secs = existing_secs if existing_secs else sections_clean
        for sec in target_secs:
            if sec in sections_clean:
                valid_pairs.append((g, sec))

    # Load active teacher assignments for academic_year
    ta_rows = (
        db.query(TeacherAssignmentDB, UserDB)
        .join(UserDB, TeacherAssignmentDB.teacher_user_id == UserDB.id)
        .filter(
            TeacherAssignmentDB.school_id == school_id,
            TeacherAssignmentDB.academic_year == academic_year,
            TeacherAssignmentDB.is_active == True,
        )
        .all()
    )

    common_subjects = []
    class_specific_subjects = []
    optional_elective_subjects = []
    subjects_by_grade: Dict[str, int] = {g: 0 for g in grades_clean}

    for subj in all_subjects:
        app_grades_set = set()
        app_pairs = []
        missing_teachers = []
        assigned_teachers = []
        elective_notes = []
        eligible_count = 0

        for g, sec in valid_pairs:
            cls_students = students_by_cs.get((g, sec), [])
            applies, note = subject_applies_to_grade_section(subj, g, sec, level_grade_map, cls_students)
            if not applies:
                continue
            app_grades_set.add(g)
            app_pairs.append({"grade": g, "section": sec})
            subjects_by_grade[g] = subjects_by_grade.get(g, 0) + 1
            if note and note not in elective_notes:
                elective_notes.append(note)

            elig = resolve_eligible_students_for_subject(db, school_id, g, sec, subj)
            eligible_count += len(elig)

            matched_teachers = [
                {
                    "id": str(u.id),
                    "name": u.full_name or u.email,
                    "grade": g,
                    "section": sec,
                    "role_type": ta.role_type,
                }
                for ta, u in ta_rows
                if str(ta.grade).strip().upper() == g.upper()
                and str(ta.section).strip().upper() == sec.upper()
                and (str(ta.subject_id) == str(subj.id) or ((ta.role_type or "").lower() == "classteacher" and ta.subject_id is None))
            ]
            if matched_teachers:
                assigned_teachers.extend(matched_teachers)
            else:
                missing_teachers.append(f"{g}-{sec}")

        if not app_pairs:
            continue

        item = {
            "subject_id": str(subj.id),
            "subject_name": subj.name,
            "subject_code": subj.code,
            "subject_type": (subj.subject_type or "core").lower(),
            "applicable_streams": subj.get_applicable_streams(),
            "applicable_grades": sorted(app_grades_set, key=lambda x: (0, int(x)) if x.isdigit() else (1, x)),
            "applicable_class_sections": app_pairs,
            "assigned_teachers": assigned_teachers,
            "missing_teacher_sections": missing_teachers,
            "elective_notes": elective_notes,
            "eligible_student_count": eligible_count,
        }

        if item["subject_type"] == "elective" or item["applicable_streams"]:
            optional_elective_subjects.append(item)
        elif len(app_grades_set) == len(grades_clean) and len(grades_clean) > 0:
            common_subjects.append(item)
        else:
            class_specific_subjects.append(item)

    classes_without_subjects = [g for g, cnt in subjects_by_grade.items() if cnt == 0]

    return {
        "academic_year": academic_year,
        "selected_grades": grades_clean,
        "selected_sections": sections_clean,
        "valid_class_sections": [{"grade": g, "section": s} for g, s in valid_pairs],
        "common_subjects": common_subjects,
        "class_specific_subjects": class_specific_subjects,
        "optional_elective_subjects": optional_elective_subjects,
        "classes_without_subjects": classes_without_subjects,
    }


def suggest_exam_dates(
    db: Session,
    school_id: str,
    start_dt: date,
    end_dt: date,
    subject_ids: List[str],
    grades: List[str],
    sections: List[str],
) -> Dict[str, Any]:
    """Suggest working-day exam dates avoiding Sundays, HolidayDB, and existing ExamPaperDB overlaps."""
    holidays = (
        db.query(HolidayDB)
        .filter(
            HolidayDB.school_id == school_id,
            HolidayDB.end_date >= start_dt,
            HolidayDB.start_date <= end_dt,
        )
        .all()
    )
    holiday_dates = set()
    for h in holidays:
        cur = max(start_dt, h.start_date)
        lim = min(end_dt, h.end_date)
        while cur <= lim:
            holiday_dates.add(cur)
            cur += timedelta(days=1)

    existing_papers = (
        db.query(ExamPaperDB)
        .filter(
            ExamPaperDB.school_id == school_id,
            ExamPaperDB.exam_date >= start_dt,
            ExamPaperDB.exam_date <= end_dt,
            ExamPaperDB.grade.in_(grades) if grades else True,
        )
        .all()
    )
    busy_dates = {p.exam_date for p in existing_papers if p.exam_date and (not sections or p.section in sections)}

    working_days: List[date] = []
    cur = start_dt
    while cur <= end_dt:
        if cur.weekday() != 6 and cur not in holiday_dates:
            working_days.append(cur)
        cur += timedelta(days=1)

    preferred_days = [d for d in working_days if d not in busy_dates] or working_days or [start_dt]
    suggestions: Dict[str, str] = {}
    for idx, sid in enumerate(subject_ids):
        chosen = preferred_days[idx % len(preferred_days)]
        suggestions[str(sid)] = chosen.isoformat()

    return {
        "suggestions": suggestions,
        "working_days": [d.isoformat() for d in working_days],
        "skipped_holidays": sorted(d.isoformat() for d in holiday_dates),
    }
