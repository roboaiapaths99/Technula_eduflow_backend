"""
Homework and Assignment Diary API.
SECURED: All school_id values come from JWT user context, never from client.
"""
from __future__ import annotations
import io
import os
from datetime import date, datetime, timezone
from typing import Optional, List, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from PIL import Image
from sqlalchemy.orm import Session
from sqlalchemy import func

from db.session import get_db
from models.homework_db import HomeworkDB, HomeworkSubmissionDB
from models.subject import Subject
from models.student_db import StudentDB
from models.user_db import UserDB
from models.parent_student_db import ParentStudentDB
from auth.dependencies import require_role, get_current_user
from services.storage_service import upload_bytes

router = APIRouter(prefix="/homework", tags=["Homework Diary"])


def _emit_homework_update(school_id, payload: Optional[Dict[str, Any]] = None) -> None:
    """Broadcast realtime WebSocket homework update to connected school clients."""
    try:
        from services.websocket_manager import manager
        manager.emit_school_data_updated(str(school_id), "homework", payload or {})
    except Exception:
        pass

ALLOWED_HW_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
ALLOWED_HW_SUBMISSION_EXTS = ALLOWED_HW_IMAGE_EXTS | {".pdf"}
MAX_HW_PDF_SIZE = 10 * 1024 * 1024  # 10 MB
MAX_HW_IMAGE_SIZE = 5 * 1024 * 1024  # 5 MB


@router.post("/")
def create_homework(
    payload: dict,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)  # SECURE: from JWT
    grade = payload.get("grade")
    section = (payload.get("section") or "A").upper()
    subject_id = payload.get("subject_id")
    title = payload.get("title")
    description = payload.get("description", "")
    due_date_str = payload.get("due_date")
    priority = payload.get("priority", "MEDIUM")
    submission_mode = (payload.get("submission_mode") or "ONLINE_UPLOAD").upper()
    if submission_mode not in ("ONLINE_UPLOAD", "MANUAL_IN_SCHOOL"):
        submission_mode = "ONLINE_UPLOAD"
    attachment_url = payload.get("attachment_url")

    if not grade or not subject_id or not title or not due_date_str:
        raise HTTPException(status_code=400, detail="Missing required homework fields")

    due_d = datetime.strptime(due_date_str, "%Y-%m-%d").date()

    hw = HomeworkDB(
        school_id=school_id,
        grade=grade,
        section=section,
        subject_id=subject_id,
        posted_by=user.id,  # from JWT user
        title=title,
        description=description,
        due_date=due_d,
        priority=priority,
        submission_mode=submission_mode,
        attachment_url=attachment_url,
        is_active=True,
    )
    db.add(hw)
    db.commit()
    db.refresh(hw)

    # Multi-channel auto-dispatch to parents of this class
    try:
        from models.parent_student_db import ParentStudentDB
        from models.user_db import UserDB
        from services.notification_service import dispatch_multi_channel_notification
        subject = db.query(Subject).filter(Subject.id == subject_id).first()
        subj_name = subject.name if subject else "Academic"

        class_students = db.query(StudentDB.id).filter(
            StudentDB.school_id == school_id,
            func.upper(func.trim(StudentDB.grade)) == str(grade or "").strip().upper(),
            func.upper(func.trim(StudentDB.section)) == str(section or "").strip().upper(),
            StudentDB.is_active == True
        ).all()
        student_ids = [s[0] for s in class_students]

        if student_ids:
            parents = (
                db.query(UserDB)
                .join(ParentStudentDB, ParentStudentDB.parent_user_id == UserDB.id)
                .filter(ParentStudentDB.student_id.in_(student_ids))
                .all()
            )
            seen_parent_ids = set()
            for p in parents:
                if p.id not in seen_parent_ids:
                    seen_parent_ids.add(p.id)
                    dispatch_multi_channel_notification(
                        db=db,
                        school_id=school_id,
                        user_id=p.id,
                        title=f"📚 New Homework: {subj_name}",
                        message=f"{title} (Due: {due_date_str})",
                        event_type="HOMEWORK_ASSIGNED",
                        phone=p.phone,
                        email=p.email,
                        payload={"homework_id": str(hw.id), "grade": grade, "section": section, "screen": "homework", "type": "HOMEWORK"},
                    )
    except Exception as e:
        print(f"[Notification] Homework dispatch notice: {e}")

    _emit_homework_update(school_id, {"homework_id": str(hw.id), "grade": grade, "section": section, "action": "created"})
    return {"status": "ok", "id": str(hw.id), "message": "Homework assigned successfully"}


@router.get("/class")
def get_class_homework(
    grade: str = "10",
    section: str = "A",
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    school_id = str(user.school_id)

    homeworks = db.query(HomeworkDB).filter(
        HomeworkDB.school_id == school_id,
        HomeworkDB.grade == grade,
        HomeworkDB.section == section,
        HomeworkDB.is_active == True
    ).order_by(HomeworkDB.due_date.desc()).all()

    total_class_students = db.query(StudentDB).filter(
        StudentDB.school_id == school_id,
        func.upper(func.trim(StudentDB.grade)) == str(grade or "").strip().upper(),
        func.upper(func.trim(StudentDB.section)) == str(section or "").strip().upper(),
        StudentDB.is_active == True
    ).count() or 1

    results = []
    for hw in homeworks:
        subject = db.query(Subject).filter(Subject.id == hw.subject_id).first()
        teacher = db.query(UserDB).filter(UserDB.id == hw.posted_by).first()

        submitted_count = db.query(HomeworkSubmissionDB).filter(
            HomeworkSubmissionDB.homework_id == hw.id,
            HomeworkSubmissionDB.status.in_(["SUBMITTED", "LATE", "GRADED", "APPROVED"])
        ).count()

        results.append({
            "id": str(hw.id),
            "title": hw.title,
            "description": hw.description,
            "subject_id": str(hw.subject_id),
            "subject_name": subject.name if subject else "General",
            "teacher_name": teacher.full_name if teacher else "Faculty",
            "due_date": str(hw.due_date),
            "priority": hw.priority,
            "submission_mode": getattr(hw, "submission_mode", "ONLINE_UPLOAD") or "ONLINE_UPLOAD",
            "attachment_url": hw.attachment_url,
            "submitted_count": submitted_count,
            "total_students": total_class_students,
            "completion_rate": round((submitted_count / total_class_students) * 100.0, 1),
            "is_overdue": date.today() > hw.due_date,
        })

    return results


@router.get("/student/{student_id}")
def get_student_homework(
    student_id: str,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    student = db.query(StudentDB).filter(StudentDB.id == student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    # Verify student access
    if (getattr(user, "role", "") or "").strip().lower() != "superadmin":
        if (user.role or "").strip().lower() in ["parent", "student"]:
            link = db.query(ParentStudentDB).filter(
                ParentStudentDB.parent_user_id == user.id,
                ParentStudentDB.student_id == student_id,
            ).first()
            if not link and user.school_id and str(student.school_id) != str(user.school_id):
                raise HTTPException(status_code=403, detail="You do not have access to this student's records")
        elif user.school_id and str(student.school_id) != str(user.school_id):
            raise HTTPException(status_code=403, detail="Access denied")

    homeworks = db.query(HomeworkDB).filter(
        HomeworkDB.school_id == student.school_id,
        HomeworkDB.grade == student.grade,
        HomeworkDB.section == student.section,
        HomeworkDB.is_active == True
    ).order_by(HomeworkDB.due_date.desc()).all()

    results = []
    for hw in homeworks:
        subject = db.query(Subject).filter(Subject.id == hw.subject_id).first()
        teacher = db.query(UserDB).filter(UserDB.id == hw.posted_by).first()
        submission = db.query(HomeworkSubmissionDB).filter(
            HomeworkSubmissionDB.homework_id == hw.id,
            HomeworkSubmissionDB.student_id == student_id
        ).first()

        raw_status = submission.status if submission else "NOT_SUBMITTED"
        is_overdue = date.today() > hw.due_date and raw_status == "NOT_SUBMITTED"

        if submission and submission.status == "APPROVED":
            sub_status = "Approved"
        elif submission and submission.status in ["SUBMITTED", "GRADED"]:
            sub_status = "Submitted"
        elif submission and submission.status == "LATE":
            sub_status = "Late"
        elif is_overdue:
            sub_status = "Overdue"
        else:
            sub_status = "Pending Submission"

        results.append({
            "id": str(hw.id),
            "title": hw.title,
            "description": hw.description,
            "subject_name": subject.name if subject else "General",
            "teacher_name": teacher.full_name if teacher else "Faculty",
            "due_date": str(hw.due_date),
            "priority": hw.priority,
            "submission_mode": getattr(hw, "submission_mode", "ONLINE_UPLOAD") or "ONLINE_UPLOAD",
            "attachment_url": hw.attachment_url,
            "status": "OVERDUE" if is_overdue else raw_status,
            "submission_status": sub_status,
            "is_approved": bool(getattr(submission, "is_approved", False)) if submission else False,
            "approved_at": submission.approved_at.isoformat() if (submission and getattr(submission, "approved_at", None)) else None,
            "grade": submission.grade_value if submission else None,
            "grade_value": submission.grade_value if submission else None,
            "is_overdue": is_overdue,
            "submitted_at": submission.submitted_at.isoformat() if (submission and submission.submitted_at) else None,
            "submission_file_url": submission.submission_file_url if submission else None,
            "submission_file_name": submission.submission_file_name if submission else None,
            "remarks": submission.remarks if submission else None,
        })

    return results


@router.get("/{homework_id}/submissions")
def get_homework_submissions(
    homework_id: str,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    """Returns submission checklist for all students in the assigned class."""
    hw = db.query(HomeworkDB).filter(HomeworkDB.id == homework_id).first()
    if not hw:
        raise HTTPException(status_code=404, detail="Homework not found")

    # Verify homework belongs to user's school
    if (getattr(user, "role", "") or "").strip().lower() != "superadmin" and str(hw.school_id) != str(user.school_id):
        raise HTTPException(status_code=403, detail="Access denied")

    students = db.query(StudentDB).filter(
        StudentDB.school_id == hw.school_id,
        func.upper(func.trim(StudentDB.grade)) == str(hw.grade or "").strip().upper(),
        func.upper(func.trim(StudentDB.section)) == str(hw.section or "").strip().upper(),
        StudentDB.is_active == True,
    ).order_by(StudentDB.roll_no.asc()).all()

    existing_subs = {
        s.student_id: s
        for s in db.query(HomeworkSubmissionDB).filter(HomeworkSubmissionDB.homework_id == homework_id).all()
    }

    results = []
    for st in students:
        sub = existing_subs.get(st.id)
        results.append({
            "student_id": str(st.id),
            "student_name": st.name,
            "roll_no": st.roll_no,
            "status": sub.status if sub else "NOT_SUBMITTED",
            "submitted_at": str(sub.submitted_at) if sub and sub.submitted_at else None,
            "submission_file_url": sub.submission_file_url if sub else None,
            "submission_file_name": sub.submission_file_name if sub else None,
            "is_approved": bool(getattr(sub, "is_approved", False)) if sub else False,
            "approved_at": str(sub.approved_at) if (sub and getattr(sub, "approved_at", None)) else None,
            "remarks": sub.remarks if sub else "",
            "grade_value": sub.grade_value if sub else "",
        })

    return {
        "homework_id": homework_id,
        "title": hw.title,
        "due_date": str(hw.due_date),
        "submission_mode": getattr(hw, "submission_mode", "ONLINE_UPLOAD") or "ONLINE_UPLOAD",
        "total_students": len(students),
        "submitted_count": sum(1 for r in results if r["status"] in ["SUBMITTED", "LATE", "GRADED", "APPROVED"]),
        "submissions": results,
    }


@router.post("/{homework_id}/submit")
async def submit_student_homework(
    homework_id: str,
    student_id: str = Form(...),
    file: UploadFile = File(...),
    remarks: Optional[str] = Form(None),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Student/Parent uploads homework as PDF or Image only and automatically marks it submitted."""
    hw = db.query(HomeworkDB).filter(HomeworkDB.id == homework_id, HomeworkDB.is_active == True).first()
    if not hw:
        raise HTTPException(status_code=404, detail="Homework not found")

    student = db.query(StudentDB).filter(StudentDB.id == student_id, StudentDB.is_active == True).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    if str(student.school_id) != str(hw.school_id):
        raise HTTPException(status_code=403, detail="Student does not belong to this school")

    if (
        str(student.grade or "").strip().upper() != str(hw.grade or "").strip().upper()
        or str(student.section or "").strip().upper() != str(hw.section or "").strip().upper()
    ):
        raise HTTPException(status_code=403, detail="Homework is not assigned to this student's class")

    role_low = (getattr(user, "role", "") or "").strip().lower()
    if getattr(user, "role", None) != "SuperAdmin":
        if role_low == "parent":
            link = db.query(ParentStudentDB).filter(
                ParentStudentDB.parent_user_id == user.id,
                ParentStudentDB.student_id == student.id,
                ParentStudentDB.is_verified == True,
            ).first()
            if not link:
                raise HTTPException(status_code=403, detail="You are not authorized to submit homework for this student")
        elif role_low == "student":
            link = db.query(ParentStudentDB).filter(
                ParentStudentDB.parent_user_id == user.id,
                ParentStudentDB.student_id == student.id,
            ).first()
            if not link and user.school_id and str(student.school_id) != str(user.school_id):
                raise HTTPException(status_code=403, detail="Access denied")
        elif str(user.school_id) != str(hw.school_id):
            raise HTTPException(status_code=403, detail="Access denied")

    if not file:
        raise HTTPException(status_code=400, detail="Please attach a PDF or image file")

    orig_filename = os.path.basename(file.filename or "homework")
    ext = os.path.splitext(orig_filename)[1].lower()
    if ext not in ALLOWED_HW_SUBMISSION_EXTS:
        ct = (file.content_type or "").split(";")[0].strip().lower()
        ct_to_ext = {
            "application/pdf": ".pdf",
            "image/jpeg": ".jpg",
            "image/jpg": ".jpg",
            "image/png": ".png",
            "image/gif": ".gif",
            "image/webp": ".webp",
        }
        inferred_ext = ct_to_ext.get(ct)
        if inferred_ext:
            ext = inferred_ext
            orig_filename = f"{orig_filename}{ext}"
        else:
            raise HTTPException(
                status_code=400,
                detail="Only PDF and image files (.pdf, .jpg, .jpeg, .png, .gif, .webp) are allowed for homework submission.",
            )

    contents = await file.read()
    if not contents:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    if ext == ".pdf":
        if len(contents) > MAX_HW_PDF_SIZE:
            raise HTTPException(status_code=400, detail="PDF too large. Max size is 10MB.")
        if not contents.lstrip().startswith(b"%PDF-"):
            raise HTTPException(status_code=400, detail="Invalid PDF file.")
    else:
        if len(contents) > MAX_HW_IMAGE_SIZE:
            raise HTTPException(status_code=400, detail="Image too large. Max size is 5MB.")
        try:
            img = Image.open(io.BytesIO(contents))
            img.verify()
            if (img.format or "").upper() not in {"PNG", "JPEG", "JPG", "WEBP", "GIF"}:
                raise HTTPException(status_code=400, detail="Unsupported image format.")
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid or corrupted image file.")

    upload_res = upload_bytes(
        data=contents,
        original_filename=orig_filename,
        content_type=file.content_type,
        subfolder=f"homework_submissions/{hw.school_id}/{homework_id}",
    )

    now_utc = datetime.now(timezone.utc)
    auto_status = "LATE" if date.today() > hw.due_date else "SUBMITTED"

    existing = db.query(HomeworkSubmissionDB).filter(
        HomeworkSubmissionDB.homework_id == homework_id,
        HomeworkSubmissionDB.student_id == student.id,
    ).first()

    if existing:
        existing.status = auto_status
        existing.submitted_at = now_utc
        existing.submission_file_url = upload_res["url"]
        existing.submission_file_name = orig_filename
        if remarks is not None:
            existing.remarks = remarks.strip() or existing.remarks
        sub = existing
    else:
        sub = HomeworkSubmissionDB(
            homework_id=homework_id,
            student_id=student.id,
            status=auto_status,
            submitted_at=now_utc,
            submission_file_url=upload_res["url"],
            submission_file_name=orig_filename,
            remarks=remarks.strip() if remarks else None,
        )
        db.add(sub)

    db.commit()
    db.refresh(sub)

    # Notify the teacher who created this homework
    try:
        from services.notification_service import dispatch_multi_channel_notification
        teacher = db.query(UserDB).filter(UserDB.id == hw.posted_by).first()
        if teacher:
            dispatch_multi_channel_notification(
                db=db,
                school_id=str(hw.school_id),
                user_id=teacher.id,
                title=f"📥 Homework Submitted: {student.name}",
                message=f"{student.name} (Class {hw.grade}-{hw.section}) uploaded {hw.title}",
                event_type="HOMEWORK_SUBMITTED",
                phone=teacher.phone,
                email=teacher.email,
                payload={
                    "homework_id": str(hw.id),
                    "student_id": str(student.id),
                    "grade": hw.grade,
                    "section": hw.section,
                    "screen": "homework",
                    "type": "HOMEWORK_SUBMITTED",
                },
            )
    except Exception as e:
        print(f"[Notification] Teacher homework submission notice: {e}")

    _emit_homework_update(hw.school_id, {"homework_id": str(hw.id), "student_id": str(student.id), "action": "submitted"})

    return {
        "status": "ok",
        "homework_id": str(hw.id),
        "student_id": str(student.id),
        "submission_status": sub.status,
        "submitted_at": sub.submitted_at.isoformat() if sub.submitted_at else None,
        "submission_file_url": sub.submission_file_url,
        "submission_file_name": sub.submission_file_name,
        "message": "Homework uploaded and automatically submitted!",
    }


def _notify_student_parents(
    db: Session,
    hw: HomeworkDB,
    student_id,
    title: str,
    message: str,
    event_type: str,
) -> None:
    """Dispatch multi-channel notification (including mobile push + in-app) to verified parents of a student."""
    try:
        from services.notification_service import dispatch_multi_channel_notification
        parents = (
            db.query(UserDB)
            .join(ParentStudentDB, ParentStudentDB.parent_user_id == UserDB.id)
            .filter(
                ParentStudentDB.student_id == student_id,
                ParentStudentDB.is_verified == True,
            )
            .all()
        )
        seen = set()
        for p in parents:
            if p.id in seen:
                continue
            seen.add(p.id)
            dispatch_multi_channel_notification(
                db=db,
                school_id=str(hw.school_id),
                user_id=p.id,
                title=title,
                message=message,
                event_type=event_type,
                phone=p.phone,
                email=p.email,
                payload={
                    "homework_id": str(hw.id),
                    "student_id": str(student_id),
                    "grade": hw.grade,
                    "section": hw.section,
                    "screen": "homework",
                    "type": event_type,
                },
            )
    except Exception as e:
        print(f"[Notification] Parent homework notice: {e}")


@router.post("/{homework_id}/submissions")
def update_submissions(
    homework_id: str,
    payload: dict,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    """Teacher updates submission checklist for students (e.g. manual in-school submission)."""
    hw = db.query(HomeworkDB).filter(HomeworkDB.id == homework_id).first()
    if not hw:
        raise HTTPException(status_code=404, detail="Homework not found")

    if (getattr(user, "role", "") or "").strip().lower() != "superadmin" and str(hw.school_id) != str(user.school_id):
        raise HTTPException(status_code=403, detail="Access denied")

    submissions_data = payload.get("submissions", [])
    newly_submitted_ids = []

    for item in submissions_data:
        st_id = item.get("student_id")
        status = item.get("status", "SUBMITTED")
        remarks = item.get("remarks")

        existing = db.query(HomeworkSubmissionDB).filter(
            HomeworkSubmissionDB.homework_id == homework_id,
            HomeworkSubmissionDB.student_id == st_id,
        ).first()

        prev_status = existing.status if existing else "NOT_SUBMITTED"
        is_now_submitted = status in ["SUBMITTED", "LATE", "APPROVED"]
        was_submitted = prev_status in ["SUBMITTED", "LATE", "GRADED", "APPROVED"]

        if existing:
            existing.status = status
            existing.remarks = remarks
            if status == "APPROVED":
                existing.is_approved = True
                if not existing.approved_at:
                    existing.approved_at = datetime.now(timezone.utc)
            if status in ["SUBMITTED", "LATE", "APPROVED"] and not existing.submitted_at:
                existing.submitted_at = datetime.now(timezone.utc)
        else:
            sub = HomeworkSubmissionDB(
                homework_id=homework_id,
                student_id=st_id,
                status=status,
                remarks=remarks,
                is_approved=(status == "APPROVED"),
                approved_at=datetime.now(timezone.utc) if status == "APPROVED" else None,
                submitted_at=datetime.now(timezone.utc) if status in ["SUBMITTED", "LATE", "APPROVED"] else None,
            )
            db.add(sub)

        if is_now_submitted and not was_submitted:
            newly_submitted_ids.append(st_id)

    db.commit()

    # Notify parents for students newly marked as submitted in school
    for st_id in newly_submitted_ids:
        st = db.query(StudentDB).filter(StudentDB.id == st_id).first()
        st_name = st.name if st else "Your child"
        _notify_student_parents(
            db=db,
            hw=hw,
            student_id=st_id,
            title=f"✅ Homework Submitted: {hw.title}",
            message=f"{st_name}'s homework '{hw.title}' has been marked as submitted by the teacher.",
            event_type="HOMEWORK_SUBMITTED",
        )

    _emit_homework_update(hw.school_id, {"homework_id": str(hw.id), "action": "submissions_updated"})
    return {"status": "ok", "message": f"Updated {len(submissions_data)} submissions"}


@router.post("/{homework_id}/submissions/{student_id}/approve")
def approve_student_homework(
    homework_id: str,
    student_id: str,
    payload: Optional[dict] = None,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    """Teacher approves an uploaded student homework submission and notifies parents."""
    hw = db.query(HomeworkDB).filter(HomeworkDB.id == homework_id).first()
    if not hw:
        raise HTTPException(status_code=404, detail="Homework not found")

    if (getattr(user, "role", "") or "").strip().lower() != "superadmin" and str(hw.school_id) != str(user.school_id):
        raise HTTPException(status_code=403, detail="Access denied")

    sub = db.query(HomeworkSubmissionDB).filter(
        HomeworkSubmissionDB.homework_id == homework_id,
        HomeworkSubmissionDB.student_id == student_id,
    ).first()
    if not sub:
        raise HTTPException(status_code=404, detail="Student has not submitted this homework yet")

    sub.is_approved = True
    sub.approved_at = datetime.now(timezone.utc)
    sub.status = "APPROVED"
    if payload:
        if payload.get("remarks") is not None:
            sub.remarks = payload.get("remarks")
        if payload.get("grade_value") is not None:
            sub.grade_value = payload.get("grade_value")

    db.commit()
    db.refresh(sub)

    st = db.query(StudentDB).filter(StudentDB.id == student_id).first()
    st_name = st.name if st else "Your child"
    _notify_student_parents(
        db=db,
        hw=hw,
        student_id=student_id,
        title=f"🎉 Homework Approved: {hw.title}",
        message=f"{st_name}'s uploaded homework '{hw.title}' has been approved by the teacher.",
        event_type="HOMEWORK_APPROVED",
    )

    _emit_homework_update(hw.school_id, {"homework_id": str(hw.id), "student_id": str(student_id), "action": "approved"})
    return {
        "status": "ok",
        "student_id": str(student_id),
        "homework_id": str(homework_id),
        "submission_status": "APPROVED",
        "is_approved": True,
        "approved_at": sub.approved_at.isoformat() if sub.approved_at else None,
        "message": "Homework approved and parent notified!",
    }


@router.put("/{homework_id}")
def update_homework(
    homework_id: str,
    payload: dict,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    """Update homework title, description, due date."""
    hw = db.query(HomeworkDB).filter(HomeworkDB.id == homework_id).first()
    if not hw:
        raise HTTPException(status_code=404, detail="Homework not found")

    if (getattr(user, "role", "") or "").strip().lower() != "superadmin" and str(hw.school_id) != str(user.school_id):
        raise HTTPException(status_code=403, detail="Access denied")

    if "title" in payload and payload["title"]:
        hw.title = payload["title"].strip()
    if "description" in payload:
        hw.description = (payload["description"] or "").strip()
    if "due_date" in payload and payload["due_date"]:
        hw.due_date = datetime.strptime(payload["due_date"], "%Y-%m-%d").date()
    if "subject_name" in payload:
        hw.subject_name = payload["subject_name"]

    db.commit()
    _emit_homework_update(hw.school_id, {"homework_id": str(hw.id), "action": "updated"})
    return {"status": "ok", "message": f"Homework '{hw.title}' updated"}


@router.delete("/{homework_id}")
def delete_homework(
    homework_id: str,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    """Delete a homework assignment."""
    hw = db.query(HomeworkDB).filter(HomeworkDB.id == homework_id).first()
    if not hw:
        raise HTTPException(status_code=404, detail="Homework not found")

    if (getattr(user, "role", "") or "").strip().lower() != "superadmin" and str(hw.school_id) != str(user.school_id):
        raise HTTPException(status_code=403, detail="Access denied")

    # Delete submissions first
    db.query(HomeworkSubmissionDB).filter(HomeworkSubmissionDB.homework_id == homework_id).delete()
    db.delete(hw)
    db.commit()
    _emit_homework_update(hw.school_id, {"homework_id": str(hw.id), "action": "deleted"})
    return {"status": "ok", "message": f"Homework '{hw.title}' deleted"}
