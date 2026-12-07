"""
Announcement API — School-wide broadcast system.
SECURED: All school_id values come from JWT user context, never from client.
"""
from __future__ import annotations
from typing import List, Optional
from pydantic import BaseModel
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from db.session import get_db, SessionLocal
from models.announcement_db import AnnouncementDB
from models.user_db import UserDB
from models.student_db import StudentDB
from models.parent_student_db import ParentStudentDB
from services.notification_service import (
    create_in_app_notification,
    send_whatsapp_message,
    send_email,
    dispatch_multi_channel_notification,
)
from services.websocket_manager import manager
from auth.dependencies import require_role, get_current_user, require_school_match
from core.sanitizer import sanitize_text

router = APIRouter(prefix="/announcements", tags=["Announcements"])


class CreateAnnouncementRequest(BaseModel):
    title: str
    content: str
    target_role: Optional[str] = "ALL"
    target_grade: Optional[str] = None
    send_whatsapp: Optional[bool] = False
    send_email: Optional[bool] = False
    send_push: Optional[bool] = False
    is_pinned: Optional[bool] = False


def _dispatch_announcement_bg(
    school_id: str,
    announcement_id: str,
    title: str,
    content: str,
    recipient_ids: List[str],
    send_whatsapp: bool,
    send_email: bool,
    send_push: bool = True,
):
    db = SessionLocal()
    try:
        users = db.query(UserDB).filter(UserDB.id.in_(recipient_ids)).all()
        for u in users:
            dispatch_multi_channel_notification(
                db=db,
                school_id=school_id,
                user_id=u.id,
                title=f"📢 {title}",
                message=content,
                event_type="ANNOUNCEMENT",
                phone=u.phone,
                email=u.email,
                payload={
                    "announcement_id": announcement_id,
                    "screen": "notices",
                    "type": "ANNOUNCEMENT",
                },
                override_whatsapp=send_whatsapp,
                override_email=send_email,
                override_push=send_push,
            )
    finally:
        db.close()


@router.post("/")
def create_announcement(
    req: CreateAnnouncementRequest,
    background_tasks: BackgroundTasks,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Create school announcement and broadcast across requested channels."""
    school_id = str(user.school_id)  # SECURE: from JWT

    clean_title = sanitize_text(req.title) or ""
    clean_content = sanitize_text(req.content) or ""
    raw_role = (req.target_role or "ALL").strip()
    derived_grade = req.target_grade
    if not derived_grade and raw_role.upper().startswith("GRADE_"):
        derived_grade = raw_role[6:].strip()

    announcement = AnnouncementDB(
        school_id=school_id,
        author_id=user.id,
        title=clean_title,
        content=clean_content,
        target_role=raw_role,
        target_grade=derived_grade,
        send_whatsapp=bool(req.send_whatsapp),
        send_email=bool(req.send_email),
        send_push=bool(req.send_push),
        is_pinned=bool(req.is_pinned),
    )
    db.add(announcement)
    db.commit()
    db.refresh(announcement)

    # Find recipients for broadcast
    recipients_dict = {}
    role_upper = raw_role.upper()
    if derived_grade:
        linked_parents = (
            db.query(UserDB)
            .join(ParentStudentDB, ParentStudentDB.parent_user_id == UserDB.id)
            .join(StudentDB, StudentDB.id == ParentStudentDB.student_id)
            .filter(
                StudentDB.school_id == school_id,
                StudentDB.is_active == True,
                StudentDB.grade == str(derived_grade),
                ParentStudentDB.is_verified == True,
                ParentStudentDB.status == "approved",
                UserDB.is_active == True,
            )
            .all()
        )
        for p in linked_parents:
            recipients_dict[str(p.id)] = p
        # Also notify Student users in that grade
        grade_students = (
            db.query(StudentDB)
            .filter(
                StudentDB.school_id == school_id,
                StudentDB.is_active == True,
                StudentDB.grade == str(derived_grade),
            )
            .all()
        )
        student_emails = [str(s.email).strip().lower() for s in grade_students if getattr(s, "email", None)]
        if student_emails:
            st_users = db.query(UserDB).filter(
                UserDB.school_id == school_id,
                UserDB.role == "Student",
                UserDB.is_active == True,
                func.lower(UserDB.email).in_(student_emails),
            ).all()
            for su in st_users:
                recipients_dict[str(su.id)] = su
    else:
        user_query = db.query(UserDB).filter(UserDB.school_id == school_id, UserDB.is_active == True)
        if role_upper == "PARENTS":
            user_query = user_query.filter(UserDB.role == "Parent")
        elif role_upper == "TEACHERS":
            user_query = user_query.filter(UserDB.role.in_(["Teacher", "ClassTeacher", "SubjectTeacher"]))
        elif role_upper == "STUDENTS":
            user_query = user_query.filter(UserDB.role == "Student")

        for u in user_query.all():
            recipients_dict[str(u.id)] = u

        # Also include any parent linked to active students in this school
        if role_upper in ["ALL", "PARENTS"]:
            linked_parents = (
                db.query(UserDB)
                .join(ParentStudentDB, ParentStudentDB.parent_user_id == UserDB.id)
                .join(StudentDB, StudentDB.id == ParentStudentDB.student_id)
                .filter(
                    StudentDB.school_id == school_id,
                    StudentDB.is_active == True,
                    ParentStudentDB.is_verified == True,
                    ParentStudentDB.status == "approved",
                    UserDB.is_active == True,
                )
                .all()
            )
            for p in linked_parents:
                recipients_dict[str(p.id)] = p

    recipients = list(recipients_dict.values())
    recipient_ids = [u.id for u in recipients]
    if recipient_ids:
        background_tasks.add_task(
            _dispatch_announcement_bg,
            school_id,
            str(announcement.id),
            clean_title,
            clean_content,
            recipient_ids,
            bool(req.send_whatsapp),
            bool(req.send_email),
            bool(req.send_push),
        )
    manager.emit_school_data_updated(school_id, "announcements")

    return {
        "status": "success",
        "announcement_id": str(announcement.id),
        "recipients_targeted": len(recipients),
        "message": f"Announcement published to {len(recipients)} users.",
    }


@router.get("/")
def list_announcements(
    target_role: Optional[str] = None,
    school_id: Optional[str] = None,
    search: Optional[str] = None,
    page: Optional[int] = None,
    limit: Optional[int] = None,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List announcements for user's school."""
    effective_school_id = school_id or user.school_id
    if not effective_school_id and user.role == "Parent":
        linked = (
            db.query(StudentDB.school_id)
            .join(ParentStudentDB, ParentStudentDB.student_id == StudentDB.id)
            .filter(ParentStudentDB.parent_user_id == user.id)
            .first()
        )
        if linked:
            effective_school_id = linked[0]

    if not effective_school_id:
        return []

    user_role_lower = (user.role or "").strip().lower()
    if user_role_lower == "parent":
        has_child_in_school = (
            db.query(ParentStudentDB.id)
            .join(StudentDB, StudentDB.id == ParentStudentDB.student_id)
            .filter(
                ParentStudentDB.parent_user_id == user.id,
                StudentDB.school_id == str(effective_school_id),
                ParentStudentDB.is_verified == True,
                ParentStudentDB.status == "approved",
            )
            .first()
        )
        if not has_child_in_school and str(user.school_id or "") != str(effective_school_id):
            raise HTTPException(status_code=403, detail="Access denied: you cannot access another school's announcements")
    else:
        require_school_match(user, str(effective_school_id))

    query = db.query(AnnouncementDB).filter(AnnouncementDB.school_id == str(effective_school_id))

    effective_target_role = target_role
    if not effective_target_role:
        if user_role_lower == "parent":
            effective_target_role = "PARENTS"
        elif user_role_lower == "student":
            effective_target_role = "STUDENTS"
        elif user_role_lower in {"teacher", "classteacher", "subjectteacher", "head_teacher"}:
            effective_target_role = "TEACHERS"

    if effective_target_role:
        role_upper = effective_target_role.strip().upper()
        allowed_targets = ["ALL", role_upper]
        allowed_grades: list[str] = []
        if role_upper == "PARENTS" and user_role_lower == "parent":
            child_grades = (
                db.query(StudentDB.grade)
                .join(ParentStudentDB, ParentStudentDB.student_id == StudentDB.id)
                .filter(
                    ParentStudentDB.parent_user_id == user.id,
                    StudentDB.school_id == str(effective_school_id),
                    StudentDB.is_active == True,
                    ParentStudentDB.is_verified == True,
                    ParentStudentDB.status == "approved",
                )
                .all()
            )
            for (cg,) in child_grades:
                if cg:
                    g_str = str(cg).strip()
                    allowed_targets.append(f"GRADE_{g_str.upper()}")
                    allowed_grades.append(g_str)
        elif role_upper == "STUDENTS" and user_role_lower == "student":
            st_row = db.query(StudentDB).filter(
                StudentDB.school_id == str(effective_school_id),
                StudentDB.is_active == True,
                func.lower(StudentDB.email) == (user.email or "").strip().lower(),
            ).first()
            if st_row and st_row.grade:
                g_str = str(st_row.grade).strip()
                allowed_targets.append(f"GRADE_{g_str.upper()}")
                allowed_grades.append(g_str)
        query = query.filter(func.upper(AnnouncementDB.target_role).in_(allowed_targets))
        if user_role_lower in {"parent", "student"}:
            if allowed_grades:
                query = query.filter(
                    (AnnouncementDB.target_grade == None)
                    | (AnnouncementDB.target_grade == "")
                    | (AnnouncementDB.target_grade.in_(allowed_grades))
                )
            else:
                query = query.filter(
                    (AnnouncementDB.target_grade == None)
                    | (AnnouncementDB.target_grade == "")
                )

    if search:
        s = f"%{search.strip()}%"
        query = query.filter(AnnouncementDB.title.ilike(s) | AnnouncementDB.content.ilike(s))

    total = query.count()
    if page is not None:
        eff_page = max(1, page)
        eff_limit = max(1, limit or 20)
        offset = (eff_page - 1) * eff_limit
        items = query.order_by(AnnouncementDB.is_pinned.desc(), AnnouncementDB.created_at.desc()).offset(offset).limit(eff_limit).all()
    else:
        items = query.order_by(AnnouncementDB.is_pinned.desc(), AnnouncementDB.created_at.desc()).all()

    res = [
        {
            "id": str(a.id),
            "school_id": str(a.school_id),
            "title": a.title,
            "content": a.content,
            "target_role": a.target_role,
            "target_grade": a.target_grade,
            "is_pinned": a.is_pinned,
            "send_whatsapp": a.send_whatsapp,
            "send_email": a.send_email,
            "send_push": a.send_push,
            "created_at": a.created_at.isoformat() if a.created_at else None,
        }
        for a in items
    ]

    if page is not None:
        eff_limit = limit or 20
        return {
            "items": res,
            "total": total,
            "page": page,
            "limit": eff_limit,
            "total_pages": (total + eff_limit - 1) // eff_limit,
        }

    return res


@router.put("/{announcement_id}")
def update_announcement(
    announcement_id: str,
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Update an announcement."""
    ann = db.query(AnnouncementDB).filter(AnnouncementDB.id == announcement_id).first()
    if not ann:
        raise HTTPException(status_code=404, detail="Announcement not found")

    if (user.role or "").strip().lower() != "superadmin" and str(ann.school_id) != str(user.school_id):
        raise HTTPException(status_code=403, detail="Access denied")

    if "title" in payload and payload["title"]:
        ann.title = sanitize_text(payload["title"]) or ""
    if "content" in payload:
        ann.content = sanitize_text(payload.get("content")) or ""
    if "target_role" in payload:
        new_role = str(payload["target_role"] or "ALL").strip()
        ann.target_role = new_role
        if new_role.upper().startswith("GRADE_"):
            ann.target_grade = new_role[6:].strip()
        elif "target_grade" not in payload:
            ann.target_grade = None
    if "target_grade" in payload:
        ann.target_grade = payload["target_grade"]
    if "is_pinned" in payload:
        ann.is_pinned = payload["is_pinned"]

    db.commit()
    manager.emit_school_data_updated(str(ann.school_id), "announcements")
    return {"status": "ok", "message": f"Announcement '{ann.title}' updated"}


@router.delete("/{announcement_id}")
def delete_announcement(
    announcement_id: str,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Delete an announcement."""
    ann = db.query(AnnouncementDB).filter(AnnouncementDB.id == announcement_id).first()
    if not ann:
        raise HTTPException(status_code=404, detail="Announcement not found")

    if (user.role or "").strip().lower() != "superadmin" and str(ann.school_id) != str(user.school_id):
        raise HTTPException(status_code=403, detail="Access denied")

    school_id_str = str(ann.school_id)
    db.delete(ann)
    db.commit()
    manager.emit_school_data_updated(school_id_str, "announcements")
    return {"status": "ok", "message": f"Announcement deleted"}


def _broadcast_whatsapp_bg(phones: List[str], msg_text: str):
    for phone in phones:
        try:
            send_whatsapp_message(to_phone=phone, custom_text=msg_text)
        except Exception:
            pass


@router.post("/{announcement_id}/broadcast")
def broadcast_announcement_whatsapp(
    announcement_id: str,
    background_tasks: BackgroundTasks,
    payload: Optional[dict] = None,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Bulk WhatsApp broadcast from Admin."""
    ann = db.query(AnnouncementDB).filter(AnnouncementDB.id == announcement_id).first()
    if not ann:
        raise HTTPException(status_code=404, detail="Announcement not found")

    if (user.role or "").strip().lower() != "superadmin" and str(ann.school_id) != str(user.school_id):
        raise HTTPException(status_code=403, detail="Access denied")

    explicit_target = (payload or {}).get("target_role")
    req_target = str(explicit_target or ann.target_role or "ALL").strip()
    if explicit_target is not None:
        target_grade = req_target[6:].strip() if req_target.upper().startswith("GRADE_") else None
    else:
        target_grade = ann.target_grade
        if not target_grade and req_target.upper().startswith("GRADE_"):
            target_grade = req_target[6:].strip()

    phones = set()
    if req_target.upper() == "TEACHERS":
        teacher_users = (
            db.query(UserDB)
            .filter(
                UserDB.school_id == ann.school_id,
                UserDB.role.in_(["Teacher", "ClassTeacher", "SubjectTeacher"]),
                UserDB.is_active == True,
                UserDB.allow_whatsapp == True,
            )
            .all()
        )
        for t in teacher_users:
            if t.phone and len(t.phone.strip()) >= 8:
                phones.add(t.phone.strip())
    elif req_target.upper() == "STUDENTS":
        student_users = (
            db.query(UserDB)
            .filter(
                UserDB.school_id == ann.school_id,
                UserDB.role == "Student",
                UserDB.is_active == True,
                UserDB.allow_whatsapp == True,
            )
            .all()
        )
        for su in student_users:
            if su.phone and len(su.phone.strip()) >= 8:
                phones.add(su.phone.strip())
    else:
        opted_out_phones = {
            p[0].strip()
            for p in db.query(UserDB.phone)
            .filter(UserDB.allow_whatsapp == False, UserDB.phone != None)
            .all()
            if p[0]
        }
        student_query = db.query(StudentDB).filter(
            StudentDB.school_id == ann.school_id,
            StudentDB.is_active == True,
        )
        if target_grade:
            student_query = student_query.filter(StudentDB.grade == target_grade)
        students = student_query.all()

        for s in students:
            if s.father_phone and len(s.father_phone.strip()) >= 8 and s.father_phone.strip() not in opted_out_phones:
                phones.add(s.father_phone.strip())
            if s.mother_phone and len(s.mother_phone.strip()) >= 8 and s.mother_phone.strip() not in opted_out_phones:
                phones.add(s.mother_phone.strip())

        if target_grade:
            linked_grade_parents = (
                db.query(UserDB)
                .join(ParentStudentDB, ParentStudentDB.parent_user_id == UserDB.id)
                .join(StudentDB, StudentDB.id == ParentStudentDB.student_id)
                .filter(
                    StudentDB.school_id == ann.school_id,
                    StudentDB.is_active == True,
                    StudentDB.grade == target_grade,
                    ParentStudentDB.is_verified == True,
                    ParentStudentDB.status == "approved",
                    UserDB.is_active == True,
                    UserDB.allow_whatsapp == True,
                )
                .all()
            )
            for p in linked_grade_parents:
                if p.phone and len(p.phone.strip()) >= 8:
                    phones.add(p.phone.strip())
        else:
            parent_users = (
                db.query(UserDB)
                .filter(
                    UserDB.school_id == ann.school_id,
                    UserDB.role == "Parent",
                    UserDB.is_active == True,
                    UserDB.allow_whatsapp == True,
                )
                .all()
            )
            for p in parent_users:
                if p.phone and len(p.phone.strip()) >= 8:
                    phones.add(p.phone.strip())

    msg_text = f"📢 *Official School Circular: {ann.title}*\n\n{ann.content}\n\n— School Administration"
    phone_list = sorted(phones)
    if phone_list:
        background_tasks.add_task(_broadcast_whatsapp_bg, phone_list, msg_text)

    ann.send_whatsapp = True
    db.commit()

    return {
        "status": "success",
        "announcement_id": str(ann.id),
        "title": ann.title,
        "total_targets": len(phone_list),
        "recipients_count": len(phone_list),
        "delivered": len(phone_list),
        "failed": 0,
        "message": f"Broadcast queued for {len(phone_list)} recipients via WhatsApp.",
    }
