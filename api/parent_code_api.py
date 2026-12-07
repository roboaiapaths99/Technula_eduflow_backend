"""
Parent Link Code API — Secure parent-student linking via unique verification codes.
Flow:
1. Admin adds student → system auto-generates a unique Parent Link Code (e.g., STU-A3X7K9)
2. Admin shares the code with the parent (SMS, printout, etc.)
3. Parent registers → enters the code → auto-verified
4. Parent registers WITHOUT code → flagged as suspicious → admin must approve
"""
from __future__ import annotations
from datetime import datetime, timezone
from typing import Optional, List
from pydantic import BaseModel
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from db.session import get_db
from models.parent_link_code_db import ParentLinkCodeDB, _generate_link_code
from models.school import SchoolDB
from models.student_db import StudentDB
from models.user_db import UserDB
from models.parent_student_db import ParentStudentDB
from auth.dependencies import require_role, get_current_user
from services.pdf_service import generate_html_parent_linking_slips

router = APIRouter(prefix="/parent-codes", tags=["Parent Link Codes"])


class GenerateCodeRequest(BaseModel):
    student_id: str
    relation: Optional[str] = "Guardian"  # Father, Mother, Guardian


class VerifyCodeRequest(BaseModel):
    code: str
    parent_user_id: str


class PrintSlipsRequest(BaseModel):
    student_ids: List[str] = []
    admission_nos: List[str] = []


@router.post("/slips/html", response_class=HTMLResponse)
def render_parent_linking_slips_html(
    req: PrintSlipsRequest,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Render clean, isolated printable HTML parent linking slips for one or more students in the admin's school."""
    if not user.school_id:
        raise HTTPException(status_code=403, detail="User is not assigned to any school")
    if not req.student_ids and not req.admission_nos:
        raise HTTPException(status_code=400, detail="At least one student_id or admission_no is required")

    school_id = str(user.school_id)
    school = db.query(SchoolDB).filter(SchoolDB.id == school_id).first()
    q = db.query(StudentDB).filter(StudentDB.school_id == school_id)
    if req.student_ids:
        q = q.filter(StudentDB.id.in_(req.student_ids))
    else:
        q = q.filter(StudentDB.admission_no.in_(req.admission_nos))
    students = (
        q.order_by(StudentDB.grade.asc(), StudentDB.section.asc(), StudentDB.name.asc())
        .all()
    )
    if not students:
        raise HTTPException(status_code=404, detail="No matching students found in your school")

    slips = []
    created_any = False
    for st in students:
        existing = (
            db.query(ParentLinkCodeDB)
            .filter(
                ParentLinkCodeDB.school_id == school_id,
                ParentLinkCodeDB.student_id == st.id,
                ParentLinkCodeDB.is_used == False,
            )
            .order_by(ParentLinkCodeDB.created_at.desc())
            .first()
        )
        if not existing:
            existing = ParentLinkCodeDB(
                school_id=school_id,
                student_id=st.id,
                relation="Guardian",
                code=_generate_link_code(),
            )
            db.add(existing)
            created_any = True
        slips.append({
            "student_name": st.name,
            "admission_no": st.admission_no,
            "grade": st.grade,
            "section": st.section,
            "code": existing.code,
            "relation": existing.relation or "Parent / Guardian",
            "expires_note": "Single-use verification code • Valid until linked",
        })

    if created_any:
        db.commit()

    school_info = {
        "name": school.name if school else "School",
        "code": school.code if school else "",
        "logo_url": school.logo_url if school else None,
        "brand_color": getattr(school, "brand_color", "#4f46e5") if school else "#4f46e5",
    }
    return HTMLResponse(content=generate_html_parent_linking_slips(school_info, slips), status_code=200)


# ── Admin generates codes ────────────────────────────
@router.post("/generate")
def generate_parent_code(
    req: GenerateCodeRequest,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Admin generates a unique link code for a student's parent."""
    school_id = str(user.school_id)

    # Verify student belongs to this school
    student = db.query(StudentDB).filter(
        StudentDB.id == req.student_id,
        StudentDB.school_id == school_id,
    ).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    code = ParentLinkCodeDB(
        school_id=school_id,
        student_id=req.student_id,
        relation=req.relation or "Guardian",
        code=_generate_link_code(),
    )
    db.add(code)
    db.commit()
    db.refresh(code)

    return {
        "status": "ok",
        "code": code.code,
        "student_name": student.name,
        "student_grade": f"{student.grade}-{student.section}",
        "message": f"Parent link code generated: {code.code}. Share this with the parent.",
    }


# ── Bulk generate codes for all students ─────────────
@router.post("/generate-bulk")
@router.post("/generate-class")
def generate_bulk_codes(
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Generate link codes for all students in a grade/section who don't have one yet."""
    school_id = str(user.school_id)
    grade = payload.get("grade")
    section = payload.get("section")

    students = db.query(StudentDB).filter(
        StudentDB.school_id == school_id,
        StudentDB.grade == grade,
        StudentDB.section == section,
        StudentDB.is_active == True,
    ).all()

    generated = []
    for student in students:
        # Check if code already exists and is unused
        existing = db.query(ParentLinkCodeDB).filter(
            ParentLinkCodeDB.student_id == student.id,
            ParentLinkCodeDB.is_used == False,
        ).first()
        if existing:
            generated.append({
                "student_name": student.name,
                "admission_no": student.admission_no,
                "code": existing.code,
                "status": "existing",
            })
            continue

        code = ParentLinkCodeDB(
            school_id=school_id,
            student_id=student.id,
            code=_generate_link_code(),
        )
        db.add(code)
        generated.append({
            "student_name": student.name,
            "admission_no": student.admission_no,
            "code": code.code,
            "status": "new",
        })

    db.commit()

    return {
        "status": "ok",
        "total": len(generated),
        "codes": generated,
    }


# ── Student parent codes ─────────────────────────────
@router.get("/student/{student_id}")
def get_student_parent_codes(
    student_id: str,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Retrieve parent link codes generated for a specific student."""
    school_id = str(user.school_id)
    codes = db.query(ParentLinkCodeDB).filter(
        ParentLinkCodeDB.school_id == school_id,
        ParentLinkCodeDB.student_id == student_id,
    ).all()
    return [
        {
            "id": str(c.id),
            "code": c.code,
            "relation": c.relation,
            "is_used": c.is_used,
            "used_at": c.used_at.isoformat() if c.used_at else None,
            "created_at": c.created_at.isoformat() if c.created_at else None,
        }
        for c in codes
    ]


# ── List codes for a class ──────────────────────────
@router.get("/list")
def list_parent_codes(
    grade: Optional[str] = None,
    section: Optional[str] = None,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """List all parent link codes for admin review."""
    school_id = str(user.school_id)

    query = db.query(ParentLinkCodeDB, StudentDB).join(
        StudentDB, ParentLinkCodeDB.student_id == StudentDB.id
    ).filter(ParentLinkCodeDB.school_id == school_id)

    if grade:
        query = query.filter(StudentDB.grade == grade)
    if section:
        query = query.filter(StudentDB.section == section)

    codes = query.order_by(StudentDB.grade.asc(), StudentDB.section.asc(), StudentDB.name.asc()).all()

    return [
        {
            "id": str(c.id),
            "code": c.code,
            "student_id": str(c.student_id),
            "student_name": s.name,
            "admission_no": s.admission_no,
            "grade": s.grade,
            "section": s.section,
            "relation": c.relation,
            "is_used": c.is_used,
            "is_revoked": getattr(c, "is_revoked", False),
            "use_count": getattr(c, "use_count", 0),
            "max_uses": getattr(c, "max_uses", 1),
            "expires_at": c.expires_at.isoformat() if getattr(c, "expires_at", None) else None,
            "used_at": c.used_at.isoformat() if c.used_at else None,
            "created_at": c.created_at.isoformat() if c.created_at else None,
        }
        for c, s in codes
    ]


@router.post("/{code_id}/revoke")
def revoke_parent_code(
    code_id: str,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Revoke a Parent Link Code so it can no longer be used."""
    code_obj = db.query(ParentLinkCodeDB).filter(
        ParentLinkCodeDB.id == code_id,
        ParentLinkCodeDB.school_id == str(user.school_id),
    ).first()
    if not code_obj:
        raise HTTPException(status_code=404, detail="Parent link code not found")
    code_obj.is_revoked = True
    code_obj.revoked_at = datetime.now(timezone.utc)
    db.commit()
    return {"status": "ok", "message": f"Code {code_obj.code} has been revoked."}


# ── Verify code (used by authenticated parent) ───
@router.post("/verify")
def verify_parent_code(
    req: VerifyCodeRequest,
    user: UserDB = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Verifies a parent link code and creates the parent-student link for the authenticated user.
    """
    code_record = db.query(ParentLinkCodeDB).filter(
        ParentLinkCodeDB.code == req.code.strip().upper(),
    ).first()

    if not code_record:
        return {
            "verified": False,
            "suspicious": True,
            "message": "Invalid code. Please contact the school admin for your parent link code.",
        }

    if getattr(code_record, "is_revoked", False):
        return {
            "verified": False,
            "suspicious": True,
            "message": "This code has been revoked. Contact school admin for a new one.",
        }

    exp = getattr(code_record, "expires_at", None)
    if exp is not None:
        exp_utc = exp if exp.tzinfo is not None else exp.replace(tzinfo=timezone.utc)
        if exp_utc < datetime.now(timezone.utc):
            return {
                "verified": False,
                "suspicious": True,
                "message": "This code has expired. Contact school admin for a new one.",
            }

    if code_record.is_used:
        return {
            "verified": False,
            "suspicious": True,
            "message": "This code has already been used. Contact school admin if you need a new one.",
        }

    if (user.role or "").strip().lower() != "superadmin" and str(user.school_id or "") != str(code_record.school_id):
        raise HTTPException(status_code=403, detail="Code does not belong to your school")

    # Mark code as used and bind to authenticated user.id
    code_record.is_used = True
    code_record.used_by_user_id = user.id
    code_record.used_at = datetime.now(timezone.utc)

    # Create parent-student link
    link = ParentStudentDB(
        parent_user_id=user.id,
        student_id=code_record.student_id,
        relation=code_record.relation,
        is_primary=True,
        is_verified=True,  # Auto-verified because they had the code
    )
    db.add(link)
    db.commit()

    # Get student info for response
    student = db.query(StudentDB).filter(StudentDB.id == code_record.student_id).first()

    return {
        "verified": True,
        "suspicious": False,
        "student": {
            "id": str(student.id),
            "name": student.name,
            "grade": student.grade,
            "section": student.section,
            "admission_no": student.admission_no,
        } if student else None,
        "message": "Successfully linked to student! You can now view their data.",
    }


# ── Search & Link Child by Admission Number (Parent App) ─────
class SearchAndLinkRequest(BaseModel):
    admission_no: str
    school_id: Optional[str] = None
    link_code: Optional[str] = None
    relation: Optional[str] = "Guardian"
    reason: Optional[str] = None


@router.post("/search-and-link")
def search_and_link_child(
    req: SearchAndLinkRequest,
    user: UserDB = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Secure parent child-linking by admission number (for authenticated parents linking another child).
    - Enforces school-level tenant isolation.
    - If valid link_code provided -> Instant verified link (checks expiration, revocation, usage).
    - If parent phone matches student records -> Instant verified link.
    - Otherwise -> Pending admin approval (no student PII exposed prior to approval).
    """
    from sqlalchemy import func
    is_datetime_expired = lambda dt: (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt) < datetime.now(timezone.utc)

    adm_no = req.admission_no.strip()
    if not adm_no:
        raise HTTPException(status_code=400, detail="Admission number is required")

    user_school_id = str(user.school_id) if getattr(user, "school_id", None) else None
    if req.school_id and user_school_id and str(req.school_id) != user_school_id:
        raise HTTPException(status_code=403, detail="Cross-school student linking is forbidden.")
    target_school_id = user_school_id or req.school_id

    query = db.query(StudentDB).filter(
        func.lower(StudentDB.admission_no) == adm_no.lower(),
        StudentDB.is_active == True,
    )
    if target_school_id:
        query = query.filter(StudentDB.school_id == target_school_id)

    student = query.first()
    if not student:
        raise HTTPException(
            status_code=404,
            detail="No student found matching this admission number in your school.",
        )

    existing_link = db.query(ParentStudentDB).filter(
        ParentStudentDB.parent_user_id == user.id,
        ParentStudentDB.student_id == student.id,
    ).first()

    if existing_link and existing_link.is_verified and getattr(existing_link, "status", "approved") == "approved":
        return {
            "success": True,
            "already_linked": True,
            "verified": True,
            "student": {
                "id": str(student.id),
                "name": student.name,
                "grade": student.grade,
                "section": student.section,
                "admission_no": student.admission_no,
            },
            "message": "This student is already linked to your parent account.",
        }

    # Security Check: Validate link code strictly if provided
    code_valid = False
    if req.link_code and req.link_code.strip():
        clean_code = req.link_code.strip().upper()
        code_record = db.query(ParentLinkCodeDB).filter(
            ParentLinkCodeDB.school_id == student.school_id,
            ParentLinkCodeDB.student_id == student.id,
            ParentLinkCodeDB.code == clean_code,
        ).first()
        if not code_record:
            raise HTTPException(status_code=400, detail="Invalid Parent Link Code for this student.")
        if getattr(code_record, "is_revoked", False):
            raise HTTPException(status_code=400, detail="This Parent Link Code has been revoked.")
        if code_record.expires_at and is_datetime_expired(code_record.expires_at):
            raise HTTPException(status_code=400, detail="This Parent Link Code has expired.")
        max_uses = getattr(code_record, "max_uses", 1) or 1
        use_count = getattr(code_record, "use_count", 0) or 0
        if code_record.is_used or use_count >= max_uses:
            raise HTTPException(status_code=400, detail="This Parent Link Code has already been used.")

        code_valid = True
        code_record.use_count = use_count + 1
        if code_record.use_count >= max_uses:
            code_record.is_used = True
        code_record.used_by_user_id = user.id
        code_record.used_at = datetime.now(timezone.utc)

    # Secondary check: Phone number match
    phone_match = False
    if user.phone:
        clean_user_phone = "".join(filter(str.isdigit, user.phone))[-10:]
        father_p = "".join(filter(str.isdigit, student.father_phone or ""))[-10:]
        mother_p = "".join(filter(str.isdigit, student.mother_phone or ""))[-10:]
        emg_p = "".join(filter(str.isdigit, student.emergency_contact_phone or ""))[-10:]
        if clean_user_phone and clean_user_phone in (father_p, mother_p, emg_p):
            phone_match = True

    is_verified = code_valid or phone_match
    new_status = "approved" if is_verified else "pending"

    if existing_link and getattr(existing_link, "status", "") == "pending" and not is_verified:
        return {
            "success": True,
            "verified": False,
            "pending_approval": True,
            "already_pending": True,
            "student": {
                "admission_no": student.admission_no,
                "name": "Pending Admin Verification",
            },
            "message": "Your access request for this admission number is already pending school approval.",
        }

    if not existing_link:
        link = ParentStudentDB(
            parent_user_id=user.id,
            student_id=student.id,
            relation=req.relation or "Guardian",
            is_primary=False,
            is_verified=is_verified,
            status=new_status,
            request_reason=(req.reason or "").strip() or None,
        )
        db.add(link)
    else:
        existing_link.relation = req.relation or existing_link.relation
        existing_link.is_verified = is_verified
        existing_link.status = new_status
        if req.reason:
            existing_link.request_reason = req.reason.strip()
        existing_link.rejection_reason = None
        link = existing_link

    db.commit()

    if not is_verified:
        notify_admins_parent_link_request(db=db, school_id=student.school_id, requester=user, target_student=student, link=link)

    if is_verified:
        return {
            "success": True,
            "verified": True,
            "pending_approval": False,
            "student": {
                "id": str(student.id),
                "name": student.name,
                "grade": student.grade,
                "section": student.section,
                "admission_no": student.admission_no,
            },
            "message": "Student successfully linked and verified! You can now view their attendance, marks, and announcements.",
        }
    else:
        return {
            "success": True,
            "verified": False,
            "pending_approval": True,
            "student": {
                "admission_no": student.admission_no,
                "name": "Pending Admin Verification",
            },
            "message": "Access request submitted! School administrator approval is required before student details are shown.",
        }


# ── Pending Link Requests Queue (For School Admin) ──
@router.get("/requests/pending")
def get_pending_link_requests(
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """
    Returns unverified/pending parent-student link requests strictly scoped to the admin's school.
    """
    school_id = str(user.school_id) if getattr(user, "school_id", None) else None

    query = (
        db.query(ParentStudentDB, StudentDB, UserDB)
        .join(StudentDB, ParentStudentDB.student_id == StudentDB.id)
        .join(UserDB, ParentStudentDB.parent_user_id == UserDB.id)
        .filter(
            ParentStudentDB.is_verified == False,
            ParentStudentDB.status == "pending",
        )
    )

    if school_id:
        query = query.filter(StudentDB.school_id == school_id)

    results = query.order_by(ParentStudentDB.created_at.desc()).all()

    parent_ids = list({parent.id for _, _, parent in results})
    existing_by_parent = {}
    if parent_ids:
        existing_rows = (
            db.query(ParentStudentDB, StudentDB)
            .join(StudentDB, ParentStudentDB.student_id == StudentDB.id)
            .filter(
                ParentStudentDB.parent_user_id.in_(parent_ids),
                ParentStudentDB.is_verified == True,
                ParentStudentDB.status == "approved",
            )
            .all()
        )
        for ex_link, ex_st in existing_rows:
            existing_by_parent.setdefault(ex_link.parent_user_id, []).append({
                "student_id": str(ex_st.id),
                "student_name": ex_st.name,
                "grade": ex_st.grade,
                "section": ex_st.section,
                "admission_no": ex_st.admission_no,
                "relation": ex_link.relation or "Guardian",
            })

    out = []
    for link, student, parent in results:
        ex_children = existing_by_parent.get(parent.id, [])
        ex_summary = ", ".join(
            f"{c['student_name']}'s {c['relation']} (Class {c['grade']}-{c['section']})"
            for c in ex_children
        )
        out.append({
            "id": str(link.id),
            "parent_id": str(parent.id),
            "parent_name": parent.full_name or parent.email,
            "parent_email": parent.email,
            "parent_phone": parent.phone or "Not Provided",
            "existing_children": ex_children,
            "existing_parent_context": ex_summary or None,
            "student_id": str(student.id),
            "student_name": student.name,
            "admission_no": student.admission_no,
            "grade": student.grade,
            "section": student.section,
            "student_father_name": getattr(student, "father_name", None),
            "student_father_phone": getattr(student, "father_phone", None),
            "student_mother_name": getattr(student, "mother_name", None),
            "student_mother_phone": getattr(student, "mother_phone", None),
            "school_id": str(student.school_id),
            "relation": link.relation,
            "status": getattr(link, "status", "pending"),
            "request_reason": getattr(link, "request_reason", None),
            "created_at": link.created_at.isoformat() if link.created_at else None,
        })
    return out


def notify_admins_parent_link_request(
    db: Session,
    school_id,
    requester: UserDB,
    target_student: StudentDB,
    link: ParentStudentDB,
) -> None:
    """Notify all school Admins (Principal/Admin) with full requester & existing-child context."""
    try:
        from services.notification_service import dispatch_multi_channel_notification
        existing_rows = (
            db.query(ParentStudentDB, StudentDB)
            .join(StudentDB, ParentStudentDB.student_id == StudentDB.id)
            .filter(
                ParentStudentDB.parent_user_id == requester.id,
                ParentStudentDB.is_verified == True,
                ParentStudentDB.status == "approved",
            )
            .all()
        )
        if existing_rows:
            who_str = ", ".join(
                f"{st.name}'s {ex.relation or 'Guardian'}"
                for ex, st in existing_rows
            )
        else:
            who_str = f"{requester.full_name or 'Parent'} ({link.relation or 'Guardian'})"

        req_name = requester.full_name or requester.email or "Parent"
        req_phone = requester.phone or "Not Provided"
        req_email = requester.email or "Not Provided"
        reason_part = f" | Reason: {link.request_reason}" if getattr(link, "request_reason", None) else ""

        title = f"🔗 Parent Link Request: {who_str} → {target_student.name}"
        message = (
            f"{who_str} requested to link {target_student.name} "
            f"(Class {target_student.grade}-{target_student.section}, Adm: {target_student.admission_no}) "
            f"as {link.relation or 'Guardian'}. "
            f"Requester: {req_name} | Phone: {req_phone} | Email: {req_email}{reason_part}"
        )

        admins = db.query(UserDB).filter(
            UserDB.school_id == school_id,
            UserDB.role == "Admin",
            UserDB.is_active == True,
        ).all()
        for adm in admins:
            dispatch_multi_channel_notification(
                db=db,
                school_id=str(school_id),
                user_id=adm.id,
                title=title,
                message=message,
                event_type="PARENT_LINK_REQUESTED",
                phone=adm.phone,
                email=adm.email,
                payload={
                    "link_id": str(link.id),
                    "student_id": str(target_student.id),
                    "parent_id": str(requester.id),
                    "parent_name": req_name,
                    "parent_phone": req_phone,
                    "parent_email": req_email,
                    "existing_parent_context": who_str,
                    "screen": "profile_reviews",
                    "type": "PARENT_LINK_REQUESTED",
                },
            )
    except Exception as e:
        print(f"[Notification] Admin parent link request notice: {e}")

    try:
        from services.websocket_manager import manager
        manager.emit_school_data_updated(str(school_id), "parent_links", {"link_id": str(link.id), "action": "requested"})
    except Exception:
        pass


@router.get("/links/all")
def get_all_guardian_links(
    status: Optional[str] = None,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Returns parent-student links for the admin's school (for reviewing/revoking access)."""
    school_id = str(user.school_id) if getattr(user, "school_id", None) else None
    query = (
        db.query(ParentStudentDB, StudentDB, UserDB)
        .join(StudentDB, ParentStudentDB.student_id == StudentDB.id)
        .join(UserDB, ParentStudentDB.parent_user_id == UserDB.id)
    )
    if school_id:
        query = query.filter(StudentDB.school_id == school_id)
    if status:
        query = query.filter(ParentStudentDB.status == status.lower())
    results = query.order_by(ParentStudentDB.created_at.desc()).limit(200).all()
    return [
        {
            "id": str(link.id),
            "parent_id": str(parent.id),
            "parent_name": parent.full_name or parent.email,
            "parent_phone": parent.phone or "Not Provided",
            "student_id": str(student.id),
            "student_name": student.name,
            "admission_no": student.admission_no,
            "grade": student.grade,
            "section": student.section,
            "relation": link.relation,
            "is_verified": link.is_verified,
            "status": getattr(link, "status", "approved" if link.is_verified else "pending"),
            "request_reason": getattr(link, "request_reason", None),
            "rejection_reason": getattr(link, "rejection_reason", None),
            "created_at": link.created_at.isoformat() if link.created_at else None,
        }
        for link, student, parent in results
    ]


@router.post("/requests/{link_id}/approve")
def approve_parent_link(
    link_id: str,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """
    Approve an unverified parent-student link. Scoped to the admin's school.
    Dispatches in-app notification so Parent App updates in real-time.
    """
    link = db.query(ParentStudentDB).filter(ParentStudentDB.id == link_id).first()
    if not link:
        raise HTTPException(status_code=404, detail="Link request not found")

    student = db.query(StudentDB).filter(StudentDB.id == link.student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Associated student not found")

    if getattr(user, "school_id", None) and str(student.school_id) != str(user.school_id):
        raise HTTPException(status_code=403, detail="Forbidden: Cannot approve link for another school's student")

    link.is_verified = True
    link.status = "approved"
    link.rejection_reason = None
    link.reviewed_by = user.id
    link.reviewed_at = datetime.now(timezone.utc)
    db.commit()

    try:
        from services.websocket_manager import manager
        manager.emit_school_data_updated(student.school_id, "parent_links", {"link_id": str(link.id)})
    except Exception:
        pass

    # Dispatch multi-channel notification (in-app + push + email/WhatsApp) to parent
    try:
        from services.notification_service import dispatch_multi_channel_notification
        parent_user = db.query(UserDB).filter(UserDB.id == link.parent_user_id).first()
        if parent_user:
            dispatch_multi_channel_notification(
                db=db,
                school_id=str(student.school_id),
                user_id=parent_user.id,
                title="Student Profile Linked! 🎓",
                message=f"School Admin approved linking for {student.name} (Class {student.grade}-{student.section}, Adm: {student.admission_no}). The profile is now active in your app!",
                event_type="STUDENT_LINK_APPROVED",
                phone=parent_user.phone,
                email=parent_user.email,
                payload={
                    "student_id": str(student.id),
                    "admission_no": student.admission_no,
                    "student_name": student.name,
                    "screen": "home",
                    "type": "STUDENT_LINK_APPROVED",
                },
            )
    except Exception as e:
        print(f"[Notification] Parent link approval notice: {e}")

    return {
        "status": "ok",
        "message": f"Parent verified and linked to {student.name} ({student.admission_no})",
    }


@router.post("/requests/{link_id}/reject")
def reject_parent_link(
    link_id: str,
    payload: Optional[dict] = None,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """
    Reject an unverified parent-student link request while keeping the rejected status visible to the parent.
    """
    link = db.query(ParentStudentDB).filter(ParentStudentDB.id == link_id).first()
    if not link:
        raise HTTPException(status_code=404, detail="Link request not found")

    student = db.query(StudentDB).filter(StudentDB.id == link.student_id).first()
    if student and getattr(user, "school_id", None) and str(student.school_id) != str(user.school_id):
        raise HTTPException(status_code=403, detail="Forbidden: Cannot reject link for another school's student")

    parent_user_id = link.parent_user_id
    student_name = student.name if student else "Student"
    reason = ((payload or {}).get("reason") or "Identity could not be verified by school admin.").strip()

    link.is_verified = False
    link.status = "rejected"
    link.rejection_reason = reason
    link.reviewed_by = user.id
    link.reviewed_at = datetime.now(timezone.utc)
    db.commit()

    try:
        from services.websocket_manager import manager
        if student:
            manager.emit_school_data_updated(student.school_id, "parent_links", {"link_id": str(link.id), "action": "rejected"})
    except Exception:
        pass

    try:
        from services.notification_service import dispatch_multi_channel_notification
        parent_user = db.query(UserDB).filter(UserDB.id == parent_user_id).first()
        if parent_user:
            adm_no = student.admission_no if student else ""
            dispatch_multi_channel_notification(
                db=db,
                school_id=str(student.school_id) if student else str(getattr(user, "school_id", "")),
                user_id=parent_user.id,
                title="Student Link Request Declined ❌",
                message=f"Link request for {student_name} (Adm #{adm_no}) was declined by school administration. Reason: {reason}",
                event_type="STUDENT_LINK_REJECTED",
                phone=parent_user.phone,
                email=parent_user.email,
                payload={
                    "admission_no": adm_no,
                    "student_name": student_name,
                    "screen": "home",
                    "type": "STUDENT_LINK_REJECTED",
                },
            )
    except Exception as e:
        print(f"[Notification] Parent link rejection notice: {e}")

    return {
        "status": "ok",
        "message": "Parent link request was rejected.",
    }


@router.post("/links/{link_id}/revoke")
def revoke_parent_link(
    link_id: str,
    payload: Optional[dict] = None,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Revoke an existing approved parent-student link so the parent immediately loses access."""
    link = db.query(ParentStudentDB).filter(ParentStudentDB.id == link_id).first()
    if not link:
        raise HTTPException(status_code=404, detail="Parent-student link not found")

    student = db.query(StudentDB).filter(StudentDB.id == link.student_id).first()
    if student and getattr(user, "school_id", None) and str(student.school_id) != str(user.school_id):
        raise HTTPException(status_code=403, detail="Forbidden: Cannot revoke link for another school's student")

    reason = ((payload or {}).get("reason") or "Access revoked by school administrator.").strip()
    link.is_verified = False
    link.status = "revoked"
    link.rejection_reason = reason
    link.reviewed_by = user.id
    link.reviewed_at = datetime.now(timezone.utc)
    db.commit()

    return {"status": "ok", "message": "Parent access revoked successfully."}


