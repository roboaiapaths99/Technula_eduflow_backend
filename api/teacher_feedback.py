from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional

from sqlalchemy.orm import Session
from sqlalchemy import text, or_

from db.session import SessionLocal
from models.teacher_feedback import TeacherFeedback
from models.student_db import StudentDB
from models.teacher_assignment_db import TeacherAssignmentDB
from models.parent_student_db import ParentStudentDB
from auth.dependencies import require_role

router = APIRouter()

# ✅ run migration once (per server process)
_MIGRATED = False


def _ensure_teacher_feedback_schema(db: Session) -> None:
    """
    ✅ Safe SQLite migration without data loss:
    - Adds teacher_user_id column if missing
    - Creates unique index (student_id, exam_id, teacher_user_id)
    Legacy rows keep teacher_user_id = NULL.
    """
    global _MIGRATED
    if _MIGRATED:
        return

    try:
        if db.bind and db.bind.dialect.name != "sqlite":
            _MIGRATED = True
            return
        cols = db.execute(text("PRAGMA table_info(teacher_feedback)")).fetchall()
        col_names = {c[1] for c in cols}

        if "teacher_user_id" not in col_names:
            db.execute(text("ALTER TABLE teacher_feedback ADD COLUMN teacher_user_id INTEGER"))
            db.commit()

        db.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_teacher_feedback_student_exam_teacher "
                "ON teacher_feedback(student_id, exam_id, teacher_user_id)"
            )
        )
        db.commit()

        _MIGRATED = True
    except Exception:
        db.rollback()
        _MIGRATED = True


def get_db():
    db = SessionLocal()
    try:
        _ensure_teacher_feedback_schema(db)
        yield db
    finally:
        db.close()


class TeacherFeedbackUpsert(BaseModel):
    student_id: str
    exam_id: str
    remark: str
    note: Optional[str] = None


def _enforce_teacher_assignment(user, student: StudentDB, db: Session):
    role = (getattr(user, "role", "") or "").strip().lower()
    if role == "superadmin":
        return
    if not getattr(user, "school_id", None) or str(user.school_id) != str(student.school_id):
        raise HTTPException(status_code=403, detail="Access denied: cross-tenant student")
    if role == "admin":
        return

    if role == "parent":
        ok = (
            db.query(ParentStudentDB)
            .filter(
                ParentStudentDB.parent_user_id == user.id,
                ParentStudentDB.student_id == student.id,
                ParentStudentDB.is_verified == True,
            )
            .first()
        )
        if not ok:
            raise HTTPException(status_code=403, detail="Access denied for this student")
        return

    if role in {"teacher", "classteacher", "subjectteacher", "staff", "head_teacher"}:
        ok = (
            db.query(TeacherAssignmentDB)
            .filter(
                TeacherAssignmentDB.teacher_user_id == user.id,
                TeacherAssignmentDB.grade == str(student.grade),
                TeacherAssignmentDB.section == str(student.section),
            )
            .first()
        )
        if not ok:
            raise HTTPException(status_code=403, detail="Teacher not assigned to this class")


@router.post("/feedback")
def upsert_teacher_feedback(
    payload: TeacherFeedbackUpsert,
    db: Session = Depends(get_db),
    user=Depends(require_role(["Teacher", "Admin"])),
):
    if not (payload.remark or "").strip():
        raise HTTPException(status_code=400, detail="remark is required")

    student = db.query(StudentDB).filter(StudentDB.id == payload.student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    _enforce_teacher_assignment(user, student, db)

    role = (getattr(user, "role", "") or "").strip().lower()
    teacher_id = user.id if role in {"teacher", "classteacher", "subjectteacher", "staff", "head_teacher"} else None

    row = (
        db.query(TeacherFeedback)
        .filter(
            TeacherFeedback.student_id == payload.student_id,
            TeacherFeedback.exam_id == payload.exam_id,
        )
        .first()
    )

    if row is None:
        row = TeacherFeedback(
            school_id=student.school_id,
            teacher_id=teacher_id,
            student_id=payload.student_id,
            exam_id=payload.exam_id,
            feedback=payload.remark.strip(),
            strengths=(payload.note or "").strip() or None,
        )
        db.add(row)
    else:
        if teacher_id is not None:
            row.teacher_id = teacher_id
        row.feedback = payload.remark.strip()
        row.strengths = (payload.note or "").strip() or None

    db.commit()
    db.refresh(row)

    return {
        "item": {
            "teacher_user_id": str(row.teacher_id) if row.teacher_id else None,
            "student_id": str(row.student_id),
            "exam_id": str(row.exam_id),
            "remark": row.feedback,
            "note": row.strengths,
        }
    }


@router.get("/feedback")
def read_teacher_feedback(
    student_id: str,
    exam_id: str,
    db: Session = Depends(get_db),
    user=Depends(require_role(["Teacher", "Admin", "Parent"])),
):
    student = db.query(StudentDB).filter(StudentDB.id == student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    _enforce_teacher_assignment(user, student, db)

    row = (
        db.query(TeacherFeedback)
        .filter(
            TeacherFeedback.student_id == student_id,
            TeacherFeedback.exam_id == exam_id,
        )
        .first()
    )
    return {
        "item": {
            "teacher_user_id": str(row.teacher_id) if row.teacher_id else None,
            "student_id": str(row.student_id),
            "exam_id": str(row.exam_id),
            "remark": row.feedback,
            "note": row.strengths,
        } if row else None
    }
