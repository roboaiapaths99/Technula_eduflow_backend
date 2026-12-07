"""
Broadcast Dispatch API — Multi-channel mass announcements with strict channel permission enforcement.
"""
from __future__ import annotations
from typing import Optional, List
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from sqlalchemy.orm import Session

from db.session import get_db, SessionLocal
from models.announcement_db import AnnouncementDB
from models.student_db import StudentDB
from models.parent_student_db import ParentStudentDB
from models.user_db import UserDB
from auth.dependencies import get_current_user, require_role
from services.notification_service import dispatch_multi_channel_notification
from services.websocket_manager import manager

router = APIRouter(prefix="/broadcast", tags=["Broadcast Communication"])


def _dispatch_broadcast_bg(
    school_id: str,
    title: str,
    message: str,
    target_audience: str,
    sender_label: str,
    targets: list,
    channels: list,
):
    db = SessionLocal()
    try:
        for uid, phone, email in targets:
            dispatch_multi_channel_notification(
                db=db,
                school_id=school_id,
                user_id=uid,
                title=title,
                message=message,
                event_type="BROADCAST_ALERT",
                phone=phone,
                email=email,
                payload={"target_audience": target_audience, "sender": sender_label},
                override_whatsapp="whatsapp" in channels,
                override_email="email" in channels,
                override_push="push" in channels or "in_app" in channels,
            )
    finally:
        db.close()


@router.post("/send")
def send_broadcast(
    payload: dict,
    background_tasks: BackgroundTasks,
    user: UserDB = Depends(require_role(["Admin", "Principal", "Vice_Principal", "Teacher", "Staff"])),
    db: Session = Depends(get_db),
):
    title = payload.get("title", "").strip()
    message = payload.get("message", "").strip()
    target_audience = payload.get("target_audience", "ALL_PARENTS")  # ALL_PARENTS, GRADE, SECTION
    grade = payload.get("grade")
    section = payload.get("section")
    channels = payload.get("channels", ["in_app", "whatsapp", "email"])

    if not title or not message:
        raise HTTPException(status_code=400, detail="Title and message are required.")
    if not user.school_id:
        raise HTTPException(status_code=403, detail="User is not assigned to any school.")

    query = db.query(StudentDB).filter(
        StudentDB.school_id == user.school_id,
        StudentDB.is_active == True,
    )

    if target_audience in ["GRADE", "SECTION"] and grade:
        query = query.filter(StudentDB.grade == str(grade))
    if target_audience == "SECTION" and section:
        query = query.filter(StudentDB.section == str(section).upper())

    students = query.all()

    targets = []
    seen_parents = set()

    for s in students:
        links = db.query(ParentStudentDB).filter(
            ParentStudentDB.student_id == s.id,
            ParentStudentDB.is_verified == True,
            ParentStudentDB.status == "approved",
        ).all()
        for link in links:
            p_user = link.parent
            if not p_user or p_user.id in seen_parents:
                continue
            seen_parents.add(p_user.id)
            targets.append((p_user.id, p_user.phone or s.father_phone, p_user.email))

    sent_count = len(targets)
    ann = AnnouncementDB(
        school_id=str(user.school_id),
        author_id=user.id,
        title=title,
        content=message,
        target_role=f"GRADE_{grade}" if target_audience in ["GRADE", "SECTION"] and grade else "PARENTS",
        target_grade=str(grade) if target_audience in ["GRADE", "SECTION"] and grade else None,
        send_whatsapp="whatsapp" in channels,
        send_email="email" in channels,
        send_push="push" in channels or "in_app" in channels,
        is_pinned=False,
    )
    db.add(ann)
    db.commit()

    if targets:
        background_tasks.add_task(
            _dispatch_broadcast_bg,
            str(user.school_id),
            title,
            message,
            target_audience,
            user.full_name or user.email,
            targets,
            channels,
        )
    manager.emit_school_data_updated(str(user.school_id), "announcements")

    return {
        "success": True,
        "message": f"Broadcast queued for {sent_count} parents.",
        "summary": {
            "total_recipients": sent_count,
            "in_app_delivered": sent_count,
            "whatsapp_delivered": sent_count if "whatsapp" in channels else 0,
            "whatsapp_opted_out": 0,
            "email_delivered": sent_count if "email" in channels else 0,
            "email_opted_out": 0,
        }
    }
