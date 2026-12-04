"""
Centralized Examination Marks Authorization Service (Phase 6.4).
Policy:
- Admin / Principal / SuperAdmin: school-wide access.
- ClassTeacher (active assignment for school + academic_year + grade + section):
  authorized for ALL applicable examination subjects of that class & section.
- SubjectTeacher (active assignment for school + academic_year + grade + section + subject_id):
  authorized for that specific subject in that class & section.
- Combined: union of ClassTeacher and SubjectTeacher assignments.
- Disabled or deleted teacher accounts are always rejected (403).
"""
from __future__ import annotations
from typing import Optional, Tuple, List, Set, Dict, Any
from fastapi import HTTPException
from sqlalchemy.orm import Session
from sqlalchemy import func

from models.school import SchoolDB
from models.user_db import UserDB
from models.teacher_assignment_db import TeacherAssignmentDB


ADMIN_ROLES = {"admin", "principal", "superadmin"}


def assert_active_staff_user(db: Session, user: Any) -> UserDB:
    db_user = db.query(UserDB).filter(UserDB.id == getattr(user, "id", None)).first()
    if not db_user or not db_user.is_active or db_user.deleted_at is not None:
        raise HTTPException(status_code=403, detail="Your account is inactive or disabled.")
    return db_user


def get_school_academic_year(db: Session, school_id: str) -> str:
    sch = db.query(SchoolDB).filter(SchoolDB.id == school_id).first()
    return (sch.academic_year if sch and sch.academic_year else "2025-26").strip()


def get_teacher_assignments_for_marks(
    db: Session,
    user: Any,
    academic_year: Optional[str] = None,
) -> List[TeacherAssignmentDB]:
    db_user = assert_active_staff_user(db, user)
    ay = (academic_year or get_school_academic_year(db, str(db_user.school_id))).strip()
    all_active = (
        db.query(TeacherAssignmentDB)
        .filter(
            TeacherAssignmentDB.school_id == db_user.school_id,
            TeacherAssignmentDB.teacher_user_id == db_user.id,
            TeacherAssignmentDB.is_active == True,
            func.lower(TeacherAssignmentDB.role_type).in_(["classteacher", "subjectteacher"]),
        )
        .all()
    )
    ay_assigns = [a for a in all_active if (a.academic_year or "").strip() == ay]
    if not ay_assigns:
        return all_active
    covered_keys = {
        (str(a.grade or "").strip().upper(), str(a.section or "").strip().upper(), str(a.role_type or "").strip().lower(), str(a.subject_id or ""))
        for a in ay_assigns
    }
    merged = list(ay_assigns)
    for a in all_active:
        key = (str(a.grade or "").strip().upper(), str(a.section or "").strip().upper(), str(a.role_type or "").strip().lower(), str(a.subject_id or ""))
        if key not in covered_keys:
            merged.append(a)
            covered_keys.add(key)
    return merged


def resolve_class_subject_authorization(
    db: Session,
    user: Any,
    grade: str,
    section: str,
    academic_year: Optional[str] = None,
) -> Tuple[bool, Optional[Set[str]], str]:
    """
    Returns (is_admin_or_full_class_access, allowed_subject_ids_or_None, auth_role_label).
    Raises 403 if the user has no authorization for (grade, section).
    """
    db_user = assert_active_staff_user(db, user)
    role_lower = (db_user.role or "").strip().lower()
    if role_lower in ADMIN_ROLES:
        return True, None, "Admin"

    assigns = get_teacher_assignments_for_marks(db, db_user, academic_year)
    g_up = str(grade or "").strip().upper()
    s_up = str(section or "").strip().upper()
    matching = [
        a for a in assigns
        if str(a.grade).strip().upper() == g_up
        and str(a.section).strip().upper() == s_up
    ]
    if not matching:
        raise HTTPException(
            status_code=403,
            detail=f"You are not authorized to access marks for Class {grade}-{section}.",
        )

    has_class_teacher = any((a.role_type or "").strip().lower() == "classteacher" for a in matching)
    if has_class_teacher:
        return False, None, "ClassTeacher"

    allowed_subjs = {str(a.subject_id) for a in matching if a.subject_id}
    if not allowed_subjs:
        raise HTTPException(
            status_code=403,
            detail=f"You have no subject marks permissions for Class {grade}-{section}.",
        )
    return False, allowed_subjs, "SubjectTeacher"


def check_paper_marks_authorization(
    db: Session,
    user: Any,
    grade: str,
    section: str,
    subject_id: str,
    academic_year: Optional[str] = None,
) -> str:
    """
    Verify user is authorized for (grade, section, subject_id) in academic_year.
    Returns authorization role used ('Admin' | 'ClassTeacher' | 'SubjectTeacher').
    Raises HTTP 403 if unauthorized.
    """
    is_admin, allowed_subjs, auth_role = resolve_class_subject_authorization(
        db=db,
        user=user,
        grade=grade,
        section=section,
        academic_year=academic_year,
    )
    if is_admin or allowed_subjs is None:
        return auth_role
    if str(subject_id) not in allowed_subjs:
        raise HTTPException(
            status_code=403,
            detail=f"You are not assigned to enter or submit marks for this subject in Class {grade}-{section}.",
        )
    return auth_role
