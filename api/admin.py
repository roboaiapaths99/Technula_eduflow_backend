"""
Admin Management API — Full CRUD operations for multi-tenant school administration.
Handles:
- School overview & settings
- Student Management (List, Add, Update, Delete, Bulk CSV)
- Faculty / Teacher Management (List, Create, Assign to Classes)
- Parent Management & Parent-Student Links
- Exam Management (Create terms, dates, total marks)
- Subject Management (Add subjects, curriculum codes)
"""
from __future__ import annotations
import csv
import io
import json
import uuid
import logging
from datetime import date, datetime, timezone
from typing import List, Optional
from pydantic import BaseModel
from fastapi import APIRouter, HTTPException, Depends, UploadFile, File, Response
from sqlalchemy.orm import Session
from sqlalchemy import func

from db.session import get_db
from models.school import SchoolDB
from models.student_db import StudentDB
from models.exam import Exam
from models.subject import Subject
from models.user_db import UserDB
from models.parent_student_db import ParentStudentDB
from models.teacher_assignment_db import TeacherAssignmentDB
from models.curriculum_level_db import CurriculumLevelDB, ensure_default_curriculum_levels
from models.parent_link_code_db import ParentLinkCodeDB, _generate_link_code
from models.subscription_plan_db import SubscriptionPlanDB, PLAN_QUOTAS
from auth.dependencies import require_role
from auth.auth_service import hash_password
from core.sanitizer import validate_email, validate_phone, validate_full_name, sanitize_text

logger = logging.getLogger("api.admin")

router = APIRouter()


def _provision_parent_for_student(db: Session, school_id, clean_phone: str, full_name: str, student_id, relation: str = "Father") -> UserDB:
    """Safely find or provision a parent user account without colliding email unique constraints."""
    parent_user = db.query(UserDB).filter(
        UserDB.school_id == school_id,
        UserDB.phone == clean_phone
    ).first()

    if not parent_user:
        # Create unique school-scoped email to prevent collisions across schools
        school_suffix = str(school_id).replace("-", "")[:6]
        candidate_email = f"{clean_phone}.{school_suffix}@school.parent".lower()
        if db.query(UserDB).filter(UserDB.email == candidate_email).first():
            candidate_email = f"{clean_phone}.{uuid.uuid4().hex[:6]}@school.parent".lower()

        parent_user = UserDB(
            school_id=school_id,
            email=candidate_email,
            phone=clean_phone,
            full_name=full_name or f"Parent {clean_phone[-4:]}",
            password_hash=hash_password("Parent@123"),
            role="Parent",
            is_active=True,
            email_verified=True,
        )
        db.add(parent_user)
        db.flush()
    else:
        # If user exists, update generic name or enrich family name for siblings
        curr_name = (parent_user.full_name or "").strip()
        if full_name and (not curr_name or curr_name.startswith("Parent ") or "test parent" in curr_name.lower()):
            parent_user.full_name = full_name
        elif full_name and full_name.lower() not in curr_name.lower():
            parts = [p.strip() for p in curr_name.split("&")]
            if len(parts) == 1 and len(curr_name) + len(full_name) < 45:
                parent_user.full_name = f"{curr_name} & {full_name}"

    existing_link = db.query(ParentStudentDB).filter(
        ParentStudentDB.parent_user_id == parent_user.id,
        ParentStudentDB.student_id == student_id
    ).first()
    if not existing_link:
        link = ParentStudentDB(
            parent_user_id=parent_user.id,
            student_id=student_id,
            relation=relation,
            is_primary=True,
            is_verified=True,
        )
        db.add(link)
        db.flush()
    else:
        existing_link.is_verified = True
        existing_link.relation = relation

    return parent_user


# ─────────────────────────────────────────

# Faculty / Users Management
# ─────────────────────────────────────────
@router.get("/users")
def admin_list_users(
    role: Optional[str] = None,
    search: Optional[str] = None,
    page: Optional[int] = None,
    limit: Optional[int] = None,
    include_inactive: bool = False,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """List school users with optional search, active/inactive filtering, and pagination."""
    q = db.query(UserDB).filter(UserDB.school_id == user.school_id)
    if not include_inactive:
        q = q.filter(UserDB.is_active == True, UserDB.deleted_at.is_(None))
    if role:
        role_tokens = [r.strip() for r in str(role).split(",") if r.strip()]
        if len(role_tokens) == 1 and role_tokens[0].lower() in {"faculty", "teaching", "teachingfaculty"}:
            q = q.filter(UserDB.role.in_(["Teacher", "ClassTeacher", "SubjectTeacher"]))
        elif len(role_tokens) == 1:
            q = q.filter(UserDB.role == role_tokens[0])
        elif len(role_tokens) > 1:
            q = q.filter(UserDB.role.in_(role_tokens))
    if search:
        term = f"%{search.strip()}%"
        q = q.filter(UserDB.full_name.ilike(term) | UserDB.email.ilike(term) | UserDB.phone.ilike(term))

    total = q.count()
    q = q.order_by(UserDB.full_name.asc())

    def _serialize_user(u: UserDB, assign_map: dict) -> dict:
        return {
            "id": str(u.id),
            "email": u.email,
            "name": u.full_name,
            "full_name": u.full_name,
            "phone": u.phone,
            "role": u.role,
            "is_active": u.is_active and (getattr(u, "deleted_at", None) is None),
            "deleted_at": u.deleted_at.isoformat() if getattr(u, "deleted_at", None) else None,
            "updated_at": u.updated_at.isoformat() if getattr(u, "updated_at", None) else (u.created_at.isoformat() if getattr(u, "created_at", None) else None),
            "must_reset_password": getattr(u, "must_reset_password", False),
            "permissions": u.permissions if hasattr(u, "permissions") else {},
            "assignments": assign_map.get(str(u.id), []),
        }

    def _build_assign_map(user_rows: list[UserDB]) -> dict:
        uids = [u.id for u in user_rows]
        if not uids:
            return {}
        assigns = (
            db.query(TeacherAssignmentDB)
            .filter(
                TeacherAssignmentDB.school_id == user.school_id,
                TeacherAssignmentDB.teacher_user_id.in_(uids),
                TeacherAssignmentDB.is_active == True,
            )
            .all()
        )
        subj_ids = {a.subject_id for a in assigns if a.subject_id}
        lvl_ids = {a.curriculum_level_id for a in assigns if a.curriculum_level_id}
        subj_map = {
            str(s.id): s.name
            for s in db.query(Subject).filter(Subject.id.in_(subj_ids)).all()
        } if subj_ids else {}
        lvl_map = {
            str(l.id): l.name
            for l in db.query(CurriculumLevelDB).filter(CurriculumLevelDB.id.in_(lvl_ids)).all()
        } if lvl_ids else {}

        amap: dict[str, list] = {}
        for a in assigns:
            amap.setdefault(str(a.teacher_user_id), []).append({
                "id": str(a.id),
                "academic_year": a.academic_year or "2025-26",
                "curriculum_level_id": str(a.curriculum_level_id) if a.curriculum_level_id else None,
                "level_name": lvl_map.get(str(a.curriculum_level_id)) if a.curriculum_level_id else None,
                "grade": a.grade,
                "section": a.section,
                "stream": a.stream,
                "role_type": a.role_type,
                "subject_id": str(a.subject_id) if a.subject_id else None,
                "subject_name": subj_map.get(str(a.subject_id)) if a.subject_id else None,
                "is_active": bool(a.is_active),
            })
        return amap

    if page is not None:
        eff_page = max(1, page)
        eff_limit = max(1, limit or 20)
        offset = (eff_page - 1) * eff_limit
        rows = q.offset(offset).limit(eff_limit).all()
        amap = _build_assign_map(rows)
        items = [_serialize_user(u, amap) for u in rows]
        return {
            "items": items,
            "total": total,
            "page": eff_page,
            "limit": eff_limit,
            "total_pages": (total + eff_limit - 1) // eff_limit,
        }

    rows = q.all()
    amap = _build_assign_map(rows)
    return [_serialize_user(u, amap) for u in rows]


@router.get("/roles")
def admin_get_available_roles(
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """List standard roles plus any custom roles created in this school."""
    standard_roles = [
        "Teacher",
        "ClassTeacher",
        "SubjectTeacher",
        "Accountant",
        "Librarian",
        "Counselor",
        "Staff",
        "Admin",
    ]
    # Fetch distinct custom roles existing in this school
    custom_roles = (
        db.query(UserDB.role)
        .filter(UserDB.school_id == user.school_id, UserDB.role.isnot(None))
        .distinct()
        .all()
    )
    existing_roles = {r[0] for r in custom_roles if r[0] and r[0] not in ["SuperAdmin", "Parent"]}
    all_roles = sorted(list(set(standard_roles).union(existing_roles)))
    return {"roles": all_roles, "standard_roles": standard_roles}


def _create_faculty_user(
    db: Session,
    school_id,
    full_name: str,
    email: str,
    phone: Optional[str],
    role: str,
    password: str,
    permissions: Optional[dict] = None,
) -> UserDB:
    """Common faculty/staff creation service shared by manual Add Faculty and CSV Bulk Import."""
    from models.user_db import DEFAULT_STAFF_PERMISSIONS

    clean_role = (role or "Teacher").strip()
    perms_input = permissions or {}
    if clean_role.lower() == "admin":
        perms_final = {k: True for k in DEFAULT_STAFF_PERMISSIONS}
    else:
        perms_final = {**DEFAULT_STAFF_PERMISSIONS, **perms_input}

    new_u = UserDB(
        school_id=school_id,
        email=email.strip().lower(),
        password_hash=hash_password(password),
        full_name=full_name.strip(),
        phone=phone,
        role=clean_role,
        is_active=True,
        email_verified=True,
        must_reset_password=True,
        permissions_json=json.dumps(perms_final),
    )
    db.add(new_u)
    db.flush()
    return new_u


@router.post("/users")
def admin_create_user(
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Admin invites/creates a new teacher, staff, custom role, or parent with quota enforcement."""
    raw_email = (payload.get("email") or "").strip().lower()
    email = validate_email(raw_email, field_name="Staff Email")
    password = payload.get("password") or "School@123"
    if len(str(password)) < 6:
        raise HTTPException(status_code=400, detail="Initial password must be at least 6 characters.")
    role = (payload.get("role") or "Teacher").strip()
    full_name = validate_full_name(payload.get("full_name") or payload.get("name"), field_name="Staff Full Name")
    raw_phone = (payload.get("phone") or "").strip() or None
    phone = validate_phone(raw_phone, required=False, field_name="Staff Phone Number") if raw_phone else None
    if role.lower() == "superadmin":
        raise HTTPException(status_code=403, detail="Cannot assign SuperAdmin role")

    # Staff Quota Enforcement (Non-Parent accounts count towards staff limit)
    if role != "Parent":
        sub = db.query(SubscriptionPlanDB).filter(
            SubscriptionPlanDB.school_id == user.school_id
        ).first()
        max_staff = sub.max_staff if sub else PLAN_QUOTAS["starter"]["max_staff"]
        current_staff = db.query(UserDB).filter(
            UserDB.school_id == user.school_id,
            UserDB.role != "Parent",
            UserDB.is_active == True,
            UserDB.deleted_at.is_(None),
        ).count()

        if current_staff >= max_staff:
            raise HTTPException(
                status_code=403,
                detail=f"Staff limit reached ({current_staff}/{max_staff}). Please upgrade your subscription plan to add more staff.",
            )

    existing = db.query(UserDB).filter(func.lower(UserDB.email) == email).first()
    if existing:
        raise HTTPException(status_code=400, detail="A user with this email already exists")

    new_u = _create_faculty_user(
        db=db,
        school_id=user.school_id,
        full_name=full_name,
        email=email,
        phone=phone,
        role=role,
        password=password,
        permissions=payload.get("permissions") or {},
    )
    db.commit()
    db.refresh(new_u)

    # Dispatch credential email to new staff member
    try:
        from services.notification_service import send_email
        school = db.query(SchoolDB).filter(SchoolDB.id == user.school_id).first()
        school_name = school.name if school else "Your School"
        send_email(
            to_email=email,
            subject=f"Welcome to {school_name} — Your Login Credentials",
            html_content=f"""
            <div style="font-family: 'Segoe UI', Arial, sans-serif; max-width: 600px; margin: auto; padding: 32px; border: 1px solid #e2e8f0; border-radius: 12px; background: #fff;">
                <h2 style="color: #635bff; margin-top: 0;">Welcome to {school_name}!</h2>
                <p style="font-size: 15px; color: #334155; line-height: 1.6;">Hello <strong>{full_name}</strong>,</p>
                <p style="font-size: 15px; color: #334155; line-height: 1.6;">Your {role} account has been created. Here are your login credentials:</p>
                <div style="background: #f8fafc; padding: 16px; border-radius: 8px; margin: 16px 0;">
                    <p style="margin: 4px 0; font-size: 14px;"><strong>Email:</strong> {email}</p>
                    <p style="margin: 4px 0; font-size: 14px;"><strong>Temporary Password:</strong> {password}</p>
                </div>
                <p style="font-size: 14px; color: #ef4444; font-weight: 600;">⚠️ You will be required to change your password upon first login.</p>
                <hr style="border: none; border-top: 1px solid #e2e8f0; margin: 20px 0;" />
                <p style="font-size: 12px; color: #94a3b8;">Academic Insights AI — {school_name}</p>
            </div>
            """,
        )
    except Exception:
        pass  # Email dispatch is best-effort; don't fail user creation

    return {
        "status": "ok",
        "user": {
            "id": str(new_u.id),
            "email": new_u.email,
            "full_name": new_u.full_name,
            "role": new_u.role,
            "phone": new_u.phone,
            "is_active": new_u.is_active,
            "must_reset_password": True,
            "permissions": new_u.permissions,
        },
    }


@router.put("/users/{user_id}")
def admin_update_user(
    user_id: str,
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Admin updates faculty or staff details, role, or active status."""
    target = db.query(UserDB).filter(
        UserDB.id == user_id,
        UserDB.school_id == user.school_id,
    ).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found in your school")

    raw_name = payload.get("full_name") or payload.get("name")
    if raw_name:
        target.full_name = validate_full_name(raw_name, field_name="Staff Full Name")
    if "email" in payload and payload["email"]:
        new_email = validate_email(payload["email"], field_name="Staff Email")
        if new_email != (target.email or "").lower():
            dup = db.query(UserDB).filter(func.lower(UserDB.email) == new_email, UserDB.id != target.id).first()
            if dup:
                raise HTTPException(status_code=400, detail="A user with this email already exists")
            target.email = new_email
    if "phone" in payload:
        raw_phone = (payload["phone"] or "").strip() or None
        target.phone = validate_phone(raw_phone, required=False, field_name="Staff Phone Number") if raw_phone else None
    if "password" in payload and payload["password"]:
        if len(str(payload["password"])) < 6:
            raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")
        target.password_hash = hash_password(str(payload["password"]))
        target.must_reset_password = True
    if "role" in payload and payload["role"]:
        new_role = payload["role"].strip()
        if new_role.lower() == "superadmin":
            raise HTTPException(status_code=403, detail="Cannot assign SuperAdmin role")
        target.role = new_role
    if "is_active" in payload:
        target.is_active = bool(payload["is_active"])

    if "permissions" in payload and isinstance(payload["permissions"], dict):
        import json as _json
        target.permissions_json = _json.dumps(payload["permissions"])

    db.commit()
    db.refresh(target)

    return {
        "status": "ok",
        "user": {
            "id": str(target.id),
            "email": target.email,
            "full_name": target.full_name,
            "role": target.role,
            "phone": target.phone,
            "is_active": target.is_active,
            "must_reset_password": getattr(target, "must_reset_password", False),
            "permissions": target.permissions if hasattr(target, "permissions") else {},
        },
    }


@router.post("/users/{user_id}/reset-password")
def admin_reset_user_password(
    user_id: str,
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Admin resets a staff or user's password and forces change on next login."""
    target = db.query(UserDB).filter(
        UserDB.id == user_id,
        UserDB.school_id == user.school_id,
    ).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found in your school")

    new_password = payload.get("password") or "School@123"
    target.password_hash = hash_password(new_password)
    target.must_reset_password = True
    db.commit()

    # Dispatch email alert if configured
    try:
        from services.notification_service import send_email
        school = db.query(SchoolDB).filter(SchoolDB.id == user.school_id).first()
        school_name = school.name if school else "Your School"
        email_html = f"""
        <div style="font-family: Arial, sans-serif; padding: 20px; color: #1e293b; max-width: 600px;">
            <h2 style="color: #2563eb;">Password Reset Notice</h2>
            <p>Dear {target.full_name},</p>
            <p>Your password for <strong>{school_name}</strong> portal has been reset by the school administrator.</p>
            <div style="background: #f8fafc; padding: 15px; border-radius: 8px; border: 1px solid #e2e8f0; margin: 20px 0;">
                <p style="margin: 0 0 8px 0;"><strong>Login Email:</strong> {target.email}</p>
                <p style="margin: 0;"><strong>Temporary Password:</strong> <code style="background: #e2e8f0; padding: 2px 6px; border-radius: 4px;">{new_password}</code></p>
            </div>
            <p>Upon your next login, you will be prompted to choose a new permanent password.</p>
        </div>
        """
        send_email(to_email=target.email, subject=f"Your Password for {school_name} has been reset", html_content=email_html)
    except Exception as e:
        print(f"[AdminResetPass] Notice: {e}")

    return {
        "status": "ok",
        "message": f"Password for {target.email} has been reset to temporary password. User will be forced to change it on next login.",
    }


@router.post("/users/{user_id}/send-credentials")
def admin_send_user_credentials(
    user_id: str,
    payload: Optional[dict] = None,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Admin dispatches institutional login credentials to staff/teacher via email."""
    target = db.query(UserDB).filter(
        UserDB.id == user_id,
        UserDB.school_id == user.school_id,
    ).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found in your school")

    payload = payload or {}
    temp_password = payload.get("password") or "Staff@123"
    target.password_hash = hash_password(temp_password)
    target.must_reset_password = True
    db.commit()

    school = db.query(SchoolDB).filter(SchoolDB.id == user.school_id).first()
    school_name = school.name if school else "Institutional Portal"

    try:
        from services.notification_service import send_email
        email_html = f"""
        <div style="font-family: 'Segoe UI', Arial, sans-serif; padding: 24px; color: #0f172a; max-width: 600px; border: 1px solid #e2e8f0; border-radius: 12px; background: #ffffff;">
            <div style="border-bottom: 2px solid #2563eb; padding-bottom: 12px; margin-bottom: 18px;">
                <h2 style="color: #1e3a8a; margin: 0;">🏫 {school_name}</h2>
                <span style="color: #64748b; font-size: 13px;">Faculty & Staff Institutional Access</span>
            </div>
            <p style="font-size: 15px;">Dear <strong>{target.full_name}</strong>,</p>
            <p style="font-size: 14px; line-height: 1.5; color: #334155;">
                Your faculty account on the {school_name} management platform is active. You have been provisioned with the <strong>{target.role}</strong> role.
            </p>
            <div style="background: #f1f5f9; padding: 18px; border-radius: 8px; margin: 20px 0; border: 1px solid #cbd5e1;">
                <div style="margin-bottom: 10px; font-size: 14px;"><strong>Portal User:</strong> {target.email}</div>
                <div style="font-size: 14px;"><strong>Temporary Password:</strong> <span style="background: #ffffff; padding: 3px 8px; border-radius: 4px; font-family: monospace; font-size: 15px; font-weight: 700; border: 1px solid #94a3b8; color: #1e293b;">{temp_password}</span></div>
            </div>
            <p style="font-size: 13px; color: #64748b; line-height: 1.5;">
                🔒 <strong>Security Note:</strong> On your first sign in, you will be required to create your own secure, permanent password before accessing school records.
            </p>
            <div style="margin-top: 24px;">
                <a href="http://localhost:5173" style="background: #2563eb; color: #ffffff; padding: 12px 24px; text-decoration: none; border-radius: 8px; font-weight: 700; display: inline-block; font-size: 14px;">Log In to School Portal &rarr;</a>
            </div>
        </div>
        """
        send_email(
            to_email=target.email,
            subject=f"Welcome to {school_name} — Your Staff Login Credentials",
            html_content=email_html
        )
        email_dispatched = True
    except Exception as e:
        logger.warning(f"Failed to dispatch credentials email to {target.email}: {e}")
        email_dispatched = False

    return {
        "status": "ok",
        "email_dispatched": email_dispatched,
        "message": f"Credentials dispatched to {target.email}. Temporary password set to '{temp_password}'.",
    }


@router.delete("/users/{user_id}")
def admin_delete_user(
    user_id: str,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """
    Soft-deactivate a faculty/staff account within the admin's school:
    - Preserves historical attendance, marks, and audit records
    - Revokes active permissions, teaching assignments, and sessions
    - Prevents deactivating self or the last active school administrator
    """
    if str(user.id) == user_id:
        raise HTTPException(status_code=400, detail="Cannot deactivate your own admin account")

    target = db.query(UserDB).filter(
        UserDB.id == user_id,
        UserDB.school_id == user.school_id,
    ).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found in your school")

    if (target.role or "").strip().lower() == "admin":
        active_admins = db.query(UserDB).filter(
            UserDB.school_id == user.school_id,
            func.lower(UserDB.role) == "admin",
            UserDB.is_active == True,
            UserDB.deleted_at.is_(None),
        ).count()
        if active_admins <= 1:
            raise HTTPException(status_code=400, detail="Cannot deactivate the final active school administrator.")

    import json as _json
    from models.audit_log_db import AuditLogDB

    try:
        target.is_active = False
        target.deleted_at = datetime.now(timezone.utc)
        target.updated_by = user.id
        target.permissions_json = _json.dumps({})

        # Revoke active teaching assignments
        db.query(TeacherAssignmentDB).filter(
            TeacherAssignmentDB.school_id == user.school_id,
            TeacherAssignmentDB.teacher_user_id == target.id,
        ).delete(synchronize_session=False)

        db.add(AuditLogDB(
            school_id=user.school_id,
            user_id=user.id,
            user_email=getattr(user, "email", None),
            action="user.deactivate",
            resource_type="user",
            resource_id=str(target.id),
            details={"target_email": target.email, "target_role": target.role},
        ))
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to deactivate user: {str(e)}")

    return {"status": "ok", "message": f"Staff account {target.full_name or target.email} deactivated successfully."}


@router.post("/users/{user_id}/revoke-permissions")
def admin_revoke_user_permissions(
    user_id: str,
    payload: Optional[dict] = None,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Revoke specified (or all) feature permissions for a staff account without deactivating the account."""
    target = db.query(UserDB).filter(
        UserDB.id == user_id,
        UserDB.school_id == user.school_id,
    ).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found in your school")

    import json as _json
    from models.audit_log_db import AuditLogDB

    payload = payload or {}
    keys_to_revoke = payload.get("permission_keys")
    current_perms = target.permissions if hasattr(target, "permissions") else {}
    if isinstance(keys_to_revoke, list) and keys_to_revoke:
        for k in keys_to_revoke:
            current_perms[k] = False
    else:
        current_perms = {k: False for k in current_perms}

    target.permissions_json = _json.dumps(current_perms)
    target.updated_by = user.id
    db.add(AuditLogDB(
        school_id=user.school_id,
        user_id=user.id,
        user_email=getattr(user, "email", None),
        action="user.revoke_permissions",
        resource_type="user",
        resource_id=str(target.id),
        details={"revoked_keys": keys_to_revoke or "ALL"},
    ))
    db.commit()
    return {"status": "ok", "message": "Permissions revoked successfully.", "permissions": current_perms}


@router.post("/users/{user_id}/reactivate")
def admin_reactivate_user(
    user_id: str,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Reactivate a previously deactivated staff account within the school."""
    target = db.query(UserDB).filter(
        UserDB.id == user_id,
        UserDB.school_id == user.school_id,
    ).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found in your school")

    target.is_active = True
    target.deleted_at = None
    target.updated_by = user.id
    db.commit()
    return {"status": "ok", "message": f"Account {target.full_name or target.email} reactivated."}


# ─────────────────────────────────────────
# Student Management CRUD
# ─────────────────────────────────────────
@router.get("/students")
def admin_list_students(
    grade: Optional[str] = None,
    section: Optional[str] = None,
    search: Optional[str] = None,
    page: Optional[int] = None,
    limit: Optional[int] = None,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    q = db.query(StudentDB).filter(StudentDB.school_id == user.school_id, StudentDB.is_active == True)
    if grade:
        q = q.filter(StudentDB.grade == grade)
    if section:
        q = q.filter(StudentDB.section == section)
    if search:
        term = f"%{search.strip()}%"
        q = q.filter(
            StudentDB.name.ilike(term) |
            StudentDB.admission_no.ilike(term) |
            StudentDB.roll_no.ilike(term) |
            StudentDB.father_phone.ilike(term) |
            StudentDB.mother_phone.ilike(term)
        )

    total = q.count()
    q = q.order_by(StudentDB.grade.asc(), StudentDB.section.asc(), StudentDB.roll_no.asc())

    if page is not None:
        eff_page = max(1, page)
        eff_limit = max(1, limit or 25)
        offset = (eff_page - 1) * eff_limit
        rows = q.offset(offset).limit(eff_limit).all()
        items = [
            {
                "id": str(s.id),
                "name": s.name,
                "admission_no": s.admission_no,
                "roll_no": s.roll_no,
                "grade": s.grade,
                "section": s.section,
                "gender": s.gender,
                "dob": s.dob.isoformat() if s.dob else None,
                "photo_url": s.photo_url,
                "father_name": s.father_name,
                "father_phone": s.father_phone,
                "mother_name": s.mother_name,
                "mother_phone": s.mother_phone,
                "blood_group": s.blood_group,
                "emergency_contact_name": s.emergency_contact_name,
                "emergency_contact_phone": s.emergency_contact_phone,
                "address": s.address,
                "medical_notes": s.medical_notes,
                "previous_school": s.previous_school,
                "is_active": s.is_active,
            }
            for s in rows
        ]
        return {
            "items": items,
            "total": total,
            "page": page,
            "limit": eff_limit,
            "total_pages": (total + eff_limit - 1) // eff_limit,
        }

    rows = q.all()
    return [
        {
            "id": str(s.id),
            "name": s.name,
            "admission_no": s.admission_no,
            "roll_no": s.roll_no,
            "grade": s.grade,
            "section": s.section,
            "gender": s.gender,
            "dob": s.dob.isoformat() if s.dob else None,
            "photo_url": s.photo_url,
            "father_name": s.father_name,
            "father_phone": s.father_phone,
            "mother_name": s.mother_name,
            "mother_phone": s.mother_phone,
            "blood_group": s.blood_group,
            "emergency_contact_name": s.emergency_contact_name,
            "emergency_contact_phone": s.emergency_contact_phone,
            "address": s.address,
            "medical_notes": s.medical_notes,
            "previous_school": s.previous_school,
            "is_active": s.is_active,
        }
        for s in rows
    ]


@router.get("/students/csv-template")
def admin_download_student_csv_template():
    """Download standard CSV template for bulk student upload."""
    csv_header = "name,admission_no,grade,section,roll_no,gender,dob,father_name,father_phone,mother_name,mother_phone,blood_group,address,emergency_contact_name,emergency_contact_phone\n"
    sample_row = "Aarav Sharma,SCH-2025-001,10,A,1,Male,2010-05-15,Rajesh Sharma,9876543210,Sunita Sharma,9876543211,B+,123 Civil Lines Delhi,Rajesh Sharma,9876543210\n"
    content = csv_header + sample_row
    return Response(
        content=content,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=student_upload_template.csv"},
    )


@router.get("/students/{student_id}")
def admin_get_student_detail(
    student_id: str,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    st = db.query(StudentDB).filter(StudentDB.id == student_id, StudentDB.school_id == user.school_id).first()
    if not st:
        raise HTTPException(status_code=404, detail="Student not found")

    return {
        "id": str(st.id),
        "name": st.name,
        "admission_no": st.admission_no,
        "roll_no": st.roll_no,
        "grade": st.grade,
        "section": st.section,
        "gender": st.gender,
        "dob": st.dob.isoformat() if st.dob else None,
        "photo_url": st.photo_url,
        "blood_group": st.blood_group,
        "father_name": st.father_name,
        "father_phone": st.father_phone,
        "mother_name": st.mother_name,
        "mother_phone": st.mother_phone,
        "emergency_contact_name": st.emergency_contact_name,
        "emergency_contact_phone": st.emergency_contact_phone,
        "address": st.address,
        "medical_notes": st.medical_notes,
        "previous_school": st.previous_school,
        "is_active": st.is_active,
        "created_at": st.created_at.isoformat() if st.created_at else None,
    }


@router.post("/students")
def admin_create_student(
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    raw_name = str(payload.get("name") or "").strip()
    name = validate_full_name(raw_name, field_name="Student Name")
    admission_no = str(payload.get("admission_no") or "").strip()
    grade = str(payload.get("grade") or "").strip()
    section = str(payload.get("section") or "").strip().upper()
    raw_roll = payload.get("roll_no")
    roll_no = (str(raw_roll).strip() or None) if raw_roll is not None else None
    gender = payload.get("gender") or "Male"

    # Profile & Health Details
    photo_url = payload.get("photo_url")
    blood_group = payload.get("blood_group")
    father_name = validate_full_name(payload.get("father_name"), field_name="Father Name") if payload.get("father_name") else None
    father_phone = validate_phone(payload.get("father_phone"), required=False, field_name="Father Phone") if payload.get("father_phone") else None
    mother_name = validate_full_name(payload.get("mother_name"), field_name="Mother Name") if payload.get("mother_name") else None
    mother_phone = validate_phone(payload.get("mother_phone"), required=False, field_name="Mother Phone") if payload.get("mother_phone") else None
    emergency_contact_name = validate_full_name(payload.get("emergency_contact_name"), field_name="Emergency Contact Name") if payload.get("emergency_contact_name") else None
    emergency_contact_phone = validate_phone(payload.get("emergency_contact_phone"), required=False, field_name="Emergency Contact Phone") if payload.get("emergency_contact_phone") else None
    address = payload.get("address")
    medical_notes = payload.get("medical_notes")
    previous_school = payload.get("previous_school")
    is_active = payload.get("is_active", True)

    dob_val = payload.get("dob")
    parsed_dob = None
    if dob_val:
        try:
            if isinstance(dob_val, str) and dob_val.strip():
                parsed_dob = date.fromisoformat(dob_val.strip().split("T")[0])
        except Exception:
            parsed_dob = None

    if not name or not admission_no or not grade or not section:
        raise HTTPException(status_code=400, detail="Name, admission number, grade, and section are required")

    # Check Student Quota
    sub = db.query(SubscriptionPlanDB).filter(
        SubscriptionPlanDB.school_id == user.school_id
    ).first()
    max_students = sub.max_students if sub else PLAN_QUOTAS["starter"]["max_students"]
    current_students = db.query(StudentDB).filter(
        StudentDB.school_id == user.school_id,
        StudentDB.is_active == True,
    ).count()

    if current_students >= max_students:
        raise HTTPException(
            status_code=403,
            detail=f"Student quota reached ({current_students}/{max_students}). Please upgrade your subscription plan to enroll more students.",
        )

    exists = db.query(StudentDB).filter(
        StudentDB.school_id == user.school_id,
        StudentDB.admission_no == admission_no
    ).first()
    if exists:
        raise HTTPException(status_code=400, detail="A student with this admission number already exists")

    st = StudentDB(
        school_id=user.school_id,
        name=name,
        admission_no=admission_no,
        roll_no=roll_no,
        grade=grade,
        section=section,
        gender=gender,
        dob=parsed_dob,
        photo_url=photo_url,
        blood_group=blood_group,
        father_name=father_name,
        father_phone=father_phone,
        mother_name=mother_name,
        mother_phone=mother_phone,
        emergency_contact_name=emergency_contact_name,
        emergency_contact_phone=emergency_contact_phone,
        address=address,
        medical_notes=medical_notes,
        previous_school=previous_school,
        is_active=is_active,
    )
    db.add(st)
    db.commit()
    db.refresh(st)

    # Auto-generate unique Parent Link Code
    link_code_obj = ParentLinkCodeDB(
        school_id=user.school_id,
        student_id=st.id,
        code=_generate_link_code(),
        relation="Guardian",
    )
    db.add(link_code_obj)
    db.commit()
    db.refresh(link_code_obj)

    # Auto-provision parent account(s) if father_phone or mother_phone is provided
    phones_to_provision = []
    clean_f = "".join(filter(str.isdigit, str(father_phone or "")))
    if len(clean_f) >= 10:
        phones_to_provision.append((clean_f, father_name or f"{name}'s Father", "Father"))

    clean_m = "".join(filter(str.isdigit, str(mother_phone or "")))
    if len(clean_m) >= 10 and clean_m != clean_f:
        phones_to_provision.append((clean_m, mother_name or f"{name}'s Mother", "Mother"))

    for clean_p, p_name, rel in phones_to_provision:
        try:
            _provision_parent_for_student(
                db=db,
                school_id=user.school_id,
                clean_phone=clean_p,
                full_name=p_name,
                student_id=st.id,
                relation=rel,
            )
            db.commit()
        except Exception as e:
            logger.warning(f"Parent auto-provisioning warning ({rel}): {e}")
            db.rollback()

    return {
        "status": "ok",
        "student": {
            "id": str(st.id),
            "name": st.name,
            "admission_no": st.admission_no,
            "roll_no": st.roll_no,
            "grade": st.grade,
            "section": st.section,
            "gender": st.gender,
            "dob": st.dob.isoformat() if st.dob else None,
            "photo_url": st.photo_url,
            "blood_group": st.blood_group,
            "father_name": st.father_name,
            "father_phone": st.father_phone,
            "mother_name": st.mother_name,
            "mother_phone": st.mother_phone,
            "emergency_contact_name": st.emergency_contact_name,
            "emergency_contact_phone": st.emergency_contact_phone,
            "address": st.address,
            "medical_notes": st.medical_notes,
            "previous_school": st.previous_school,
            "is_active": st.is_active,
            "parent_link_code": link_code_obj.code,
        },
    }


@router.post("/students/upload-csv")
async def admin_upload_students_csv(
    file: UploadFile = File(...),
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """
    Bulk student CSV upload. Validates schema, checks subscription student quota,
    creates student records, and auto-generates secure parent link codes.
    """
    if not file.filename.lower().endswith(".csv"):
        raise HTTPException(status_code=400, detail="Only .csv files are supported")

    content_bytes = await file.read()
    try:
        text_content = content_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text_content = content_bytes.decode("latin-1")
        except Exception:
            raise HTTPException(status_code=400, detail="Unable to decode CSV file. Please use UTF-8 encoding.")

    reader = csv.DictReader(io.StringIO(text_content))
    if not reader.fieldnames:
        raise HTTPException(status_code=400, detail="Empty or invalid CSV file")

    required_fields = ["name", "admission_no", "grade", "section"]
    missing_fields = [f for f in required_fields if f not in [col.strip().lower() for col in reader.fieldnames]]
    if missing_fields:
        raise HTTPException(
            status_code=400,
            detail=f"CSV missing required columns: {', '.join(missing_fields)}. Required: name, admission_no, grade, section",
        )

    # Normalize column mapping
    col_map = {col.strip().lower(): col for col in reader.fieldnames}

    # Fetch Quota
    sub = db.query(SubscriptionPlanDB).filter(
        SubscriptionPlanDB.school_id == user.school_id
    ).first()
    max_students = sub.max_students if sub else PLAN_QUOTAS["starter"]["max_students"]
    current_students = db.query(StudentDB).filter(
        StudentDB.school_id == user.school_id,
        StudentDB.is_active == True,
    ).count()

    available_slots = max(0, max_students - current_students)
    if available_slots <= 0:
        raise HTTPException(
            status_code=403,
            detail=f"Student quota reached ({current_students}/{max_students}). Upgrade your plan to upload more students.",
        )

    created_students = []
    skipped_records = []
    errors = []

    rows = list(reader)
    for idx, row in enumerate(rows, start=2):
        name = (row.get(col_map.get("name", "")) or "").strip()
        admission_no = (row.get(col_map.get("admission_no", "")) or "").strip()
        grade = (row.get(col_map.get("grade", "")) or "").strip()
        section = (row.get(col_map.get("section", "")) or "").strip().upper()

        if not name or not admission_no or not grade or not section:
            errors.append(f"Row {idx}: Missing name, admission_no, grade, or section")
            continue

        if len(created_students) >= available_slots:
            skipped_records.append({
                "row": idx,
                "admission_no": admission_no,
                "name": name,
                "reason": f"Plan student quota of {max_students} reached. Upgrade plan for more capacity.",
            })
            continue

        # Check existing admission_no in this school
        existing = db.query(StudentDB).filter(
            StudentDB.school_id == user.school_id,
            StudentDB.admission_no == admission_no,
        ).first()

        if existing:
            skipped_records.append({
                "row": idx,
                "admission_no": admission_no,
                "name": name,
                "reason": "Admission number already exists in school",
            })
            continue

        # Parse optional fields
        roll_no = (row.get(col_map.get("roll_no", "")) or "").strip() or None
        gender = (row.get(col_map.get("gender", "")) or "Male").strip().capitalize()
        dob_raw = (row.get(col_map.get("dob", "")) or "").strip()
        parsed_dob = None
        if dob_raw:
            try:
                parsed_dob = date.fromisoformat(dob_raw.split("T")[0])
            except Exception:
                parsed_dob = None

        father_name = (row.get(col_map.get("father_name", "")) or "").strip() or None
        father_phone = (
            (row.get(col_map.get("father_phone", "")) or "").strip()
            or (row.get(col_map.get("parent_phone", "")) or "").strip()
            or None
        )
        mother_name = (row.get(col_map.get("mother_name", "")) or "").strip() or None
        mother_phone = (row.get(col_map.get("mother_phone", "")) or "").strip() or None
        blood_group = (row.get(col_map.get("blood_group", "")) or "").strip() or None
        address = (row.get(col_map.get("address", "")) or "").strip() or None
        emergency_contact_name = (row.get(col_map.get("emergency_contact_name", "")) or "").strip() or None
        emergency_contact_phone = (row.get(col_map.get("emergency_contact_phone", "")) or "").strip() or None

        try:
            father_phone = validate_phone(father_phone, required=False, field_name="Father Phone")
            mother_phone = validate_phone(mother_phone, required=False, field_name="Mother Phone")
            emergency_contact_phone = validate_phone(emergency_contact_phone, required=False, field_name="Emergency Contact Phone")
        except HTTPException as exc:
            errors.append(f"Row {idx}: {exc.detail}")
            continue

        st = StudentDB(
            school_id=user.school_id,
            name=name,
            admission_no=admission_no,
            roll_no=roll_no,
            grade=grade,
            section=section,
            gender=gender,
            dob=parsed_dob,
            father_name=father_name,
            father_phone=father_phone,
            mother_name=mother_name,
            mother_phone=mother_phone,
            blood_group=blood_group,
            address=address,
            emergency_contact_name=emergency_contact_name,
            emergency_contact_phone=emergency_contact_phone,
            is_active=True,
        )
        db.add(st)
        db.flush()

        # Create unique Parent Link Code
        link_code_obj = ParentLinkCodeDB(
            school_id=user.school_id,
            student_id=st.id,
            code=_generate_link_code(),
            relation="Guardian",
        )
        db.add(link_code_obj)
        db.flush()

        # Auto-provision parent account if phone provided
        parent_phone = father_phone or mother_phone
        if parent_phone:
            clean_phone = "".join(filter(str.isdigit, str(parent_phone)))
            if len(clean_phone) >= 10:
                rel = "Father" if father_phone else "Mother"
                p_name = father_name or mother_name or f"{name}'s Parent"
                _provision_parent_for_student(
                    db=db,
                    school_id=user.school_id,
                    clean_phone=clean_phone,
                    full_name=p_name,
                    student_id=st.id,
                    relation=rel,
                )

        created_students.append({
    "id": str(st.id),
    "name": st.name,
    "admission_no": st.admission_no,
    "grade": st.grade,
    "section": st.section,
    "father_phone": st.father_phone,
    "mother_phone": st.mother_phone,
    "parent_phone": st.father_phone or st.mother_phone,
    "parent_link_code": link_code_obj.code,
})

    db.commit()

    return {
        "status": "ok",
        "total_in_file": len(rows),
        "created_count": len(created_students),
        "skipped_count": len(skipped_records),
        "error_count": len(errors),
        "created_students": created_students,
        "skipped_records": skipped_records,
        "errors": errors,
        "quota_remaining": max(0, available_slots - len(created_students)),
    }


@router.put("/students/{student_id}")
def admin_update_student(
    student_id: str,
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    st = db.query(StudentDB).filter(StudentDB.id == student_id, StudentDB.school_id == user.school_id).first()
    if not st:
        raise HTTPException(status_code=404, detail="Student not found")

    for field in [
        "name", "grade", "section", "roll_no", "gender", "photo_url", "blood_group",
        "father_name", "father_phone", "mother_name", "mother_phone",
        "emergency_contact_name", "emergency_contact_phone", "address",
        "medical_notes", "previous_school", "is_active"
    ]:
        if field in payload and payload[field] is not None:
            val = payload[field]
            if field in ["father_phone", "mother_phone", "emergency_contact_phone"] and val:
                val = validate_phone(val, required=False, field_name=field.replace("_", " ").title())
            elif field in ["name", "father_name", "mother_name"] and val:
                val = validate_full_name(val, field_name=field.replace("_", " ").title())
            setattr(st, field, val)

    if "dob" in payload:
        dob_val = payload.get("dob")
        if dob_val:
            try:
                st.dob = date.fromisoformat(str(dob_val).strip().split("T")[0])
            except Exception:
                pass
        else:
            st.dob = None

    db.commit()
    db.refresh(st)
    return {
        "status": "ok",
        "message": "Student updated successfully",
        "student": {
            "id": str(st.id),
            "name": st.name,
            "admission_no": st.admission_no,
            "roll_no": st.roll_no,
            "grade": st.grade,
            "section": st.section,
            "gender": st.gender,
            "dob": st.dob.isoformat() if st.dob else None,
            "photo_url": st.photo_url,
            "blood_group": st.blood_group,
            "father_name": st.father_name,
            "father_phone": st.father_phone,
            "mother_name": st.mother_name,
            "mother_phone": st.mother_phone,
            "emergency_contact_name": st.emergency_contact_name,
            "emergency_contact_phone": st.emergency_contact_phone,
            "address": st.address,
            "medical_notes": st.medical_notes,
            "previous_school": st.previous_school,
            "is_active": st.is_active,
        }
    }


@router.delete("/students/{student_id}")
def admin_delete_student(
    student_id: str,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    st = db.query(StudentDB).filter(StudentDB.id == student_id, StudentDB.school_id == user.school_id).first()
    if not st:
        raise HTTPException(status_code=404, detail="Student not found")

    db.delete(st)
    db.commit()
    return {"status": "ok", "message": "Student deleted"}


# ── 2-Stage Bulk Import Engine ───────────────────────────────
@router.post("/students/bulk-validate")
def admin_bulk_validate_students(
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """
    Stage 1: Dry-run validation of student rows without writing to DB.
    Checks required fields, duplicate admission numbers in batch and against existing school records.
    """
    rows = payload.get("rows", [])
    if not rows:
        raise HTTPException(status_code=400, detail="No rows provided for validation")

    existing_admissions = set(
        adm[0] for adm in db.query(StudentDB.admission_no).filter(
            StudentDB.school_id == user.school_id
        ).all()
    )

    seen_in_batch = set()
    valid_rows = []
    errors = []

    for idx, row in enumerate(rows):
        row_num = idx + 1
        row = {str(k).lstrip("\ufeff").strip().lower(): v for k, v in (row or {}).items()}
        name = str(row.get("name") or "").strip()
        admission_no = str(row.get("admission_no") or "").strip()
        grade = str(row.get("grade") or "").strip()
        section = str(row.get("section") or "A").strip().upper()

        row_errors = []
        if not name:
            row_errors.append("Student Name is required")
        if not admission_no:
            row_errors.append("Admission Number is required")
        if not grade:
            row_errors.append("Grade / Class is required")

        if admission_no:
            if admission_no in existing_admissions:
                row_errors.append(f"Admission number '{admission_no}' already exists in this school")
            elif admission_no in seen_in_batch:
                row_errors.append(f"Duplicate admission number '{admission_no}' found in the import file")
            else:
                seen_in_batch.add(admission_no)

        raw_father_phone = str(row.get("father_phone") or "").strip() or str(row.get("parent_phone") or "").strip()
        raw_mother_phone = str(row.get("mother_phone") or "").strip()
        raw_emergency_phone = str(row.get("emergency_contact_phone") or "").strip()
        phones = {}
        for field, label, raw_phone in (
            ("father_phone", "Father Phone", raw_father_phone),
            ("mother_phone", "Mother Phone", raw_mother_phone),
            ("emergency_contact_phone", "Emergency Contact Phone", raw_emergency_phone),
        ):
            try:
                phones[field] = validate_phone(raw_phone, required=False, field_name=label)
            except HTTPException as exc:
                row_errors.append(str(exc.detail))

        dob_raw = str(row.get("dob") or "").strip()
        parsed_dob = None
        if dob_raw:
            try:
                parsed_dob = date.fromisoformat(dob_raw.split("T")[0])
            except ValueError:
                row_errors.append("Date of birth must use YYYY-MM-DD format")

        if row_errors:
            errors.append({
                "row": row_num,
                "admission_no": admission_no or "N/A",
                "name": name or "N/A",
                "errors": row_errors,
            })
        else:
            valid_rows.append({
                "name": name,
                "admission_no": admission_no,
                "grade": grade,
                "section": section,
                "roll_no": str(row.get("roll_no") or "").strip() or None,
                "gender": str(row.get("gender") or "Male").capitalize(),
                "father_name": str(row.get("father_name") or "").strip() or None,
                "father_phone": phones.get("father_phone"),
                "mother_name": str(row.get("mother_name") or "").strip() or None,
                "mother_phone": phones.get("mother_phone"),
                "dob": parsed_dob.isoformat() if parsed_dob else None,
                "blood_group": str(row.get("blood_group") or "").strip() or None,
                "address": str(row.get("address") or "").strip() or None,
                "emergency_contact_name": str(row.get("emergency_contact_name") or "").strip() or None,
                "emergency_contact_phone": phones.get("emergency_contact_phone"),
            })

    return {
        "total_rows": len(rows),
        "valid_count": len(valid_rows),
        "error_count": len(errors),
        "valid_rows": valid_rows,
        "errors": errors,
    }


@router.post("/students/bulk-commit")
def admin_bulk_commit_students(
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """
    Stage 2: Transactional commit of validated students.
    Creates students and auto-provisions parent user accounts.
    """
    valid_rows = payload.get("rows", [])
    if not valid_rows:
        raise HTTPException(status_code=400, detail="No valid rows provided for commit")

    # Revalidate the submitted rows rather than trusting the browser's preview.
    validation = admin_bulk_validate_students({"rows": valid_rows}, user=user, db=db)
    if validation["error_count"]:
        raise HTTPException(status_code=400, detail={
            "message": "Student import validation failed",
            "errors": validation["errors"],
        })
    valid_rows = validation["valid_rows"]

    inserted_count = 0
    parents_created = 0

    try:
        for r in valid_rows:
            st = StudentDB(
                school_id=user.school_id,
                name=r["name"],
                admission_no=r["admission_no"],
                grade=r["grade"],
                section=r["section"],
                roll_no=r.get("roll_no"),
                gender=r.get("gender", "Male"),
                dob=date.fromisoformat(r["dob"]) if r.get("dob") else None,
                father_name=r.get("father_name"),
                father_phone=r.get("father_phone"),
                mother_name=r.get("mother_name"),
                mother_phone=r.get("mother_phone"),
                blood_group=r.get("blood_group"),
                address=r.get("address"),
                emergency_contact_name=r.get("emergency_contact_name"),
                emergency_contact_phone=r.get("emergency_contact_phone"),
                is_active=True,
            )
            db.add(st)
            db.flush()
            inserted_count += 1

            # Auto-provision parent account(s)
            p_phone = st.father_phone
            m_phone = st.mother_phone
            clean_f = "".join(filter(str.isdigit, str(p_phone or "")))
            clean_m = "".join(filter(str.isdigit, str(m_phone or "")))

            if len(clean_f) >= 10:
                p_name = r.get("father_name") or f"{r['name']}'s Father"
                _provision_parent_for_student(
                    db=db,
                    school_id=user.school_id,
                    clean_phone=clean_f,
                    full_name=p_name,
                    student_id=st.id,
                    relation="Father",
                )
                parents_created += 1

            if len(clean_m) >= 10 and clean_m != clean_f:
                m_name = r.get("mother_name") or f"{r['name']}'s Mother"
                _provision_parent_for_student(
                    db=db,
                    school_id=user.school_id,
                    clean_phone=clean_m,
                    full_name=m_name,
                    student_id=st.id,
                    relation="Mother",
                )
                parents_created += 1

        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Database commit failed: {str(e)}")

    return {
        "status": "ok",
        "inserted_students": inserted_count,
        "provisioned_parents": parents_created,
        "message": f"Successfully enrolled {inserted_count} students and provisioned {parents_created} parent accounts!"
    }


# ─────────────────────────────────────────
# Bulk Faculty / Staff Ingestion
# ─────────────────────────────────────────
@router.get("/faculty/csv-template")
def admin_download_faculty_csv_template():
    """Download standard CSV template for bulk faculty & staff upload."""
    csv_header = "full_name,email,phone,role,assigned_grade,assigned_section,subject_name\n"
    sample_rows = (
        "Dr. Sunita Sharma,sunita.sharma@school.edu,9812345678,Teacher,10,A,Mathematics\n"
        "Rajesh Verma,rajesh.verma@school.edu,9823456789,ClassTeacher,9,B,Science\n"
        "Anita Desai,anita.desai@school.edu,9834567890,Teacher,11,A,English\n"
        "Manoj Gupta,manoj.gupta@school.edu,9845678901,Teacher,8,C,Social Science\n"
        "Priya Nair,priya.nair@school.edu,9856789012,SubjectTeacher,12,A,Physics\n"
        "Vikram Malhotra,vikram.m@school.edu,9867890123,Accountant,,,\n"
        "Kavita Joshi,kavita.j@school.edu,9878901234,Librarian,,,\n"
    )
    content = csv_header + sample_rows
    return Response(
        content=content,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=faculty_upload_template.csv"},
    )


_FACULTY_ROLE_MAP = {
    "teacher": "Teacher",
    "classteacher": "ClassTeacher",
    "class teacher": "ClassTeacher",
    "class_teacher": "ClassTeacher",
    "subjectteacher": "SubjectTeacher",
    "subject teacher": "SubjectTeacher",
    "subject_teacher": "SubjectTeacher",
    "staff": "Staff",
    "accountant": "Accountant",
    "librarian": "Librarian",
    "counselor": "Counselor",
    "admin": "Admin",
    "principal": "Principal",
}


def _normalize_faculty_role(raw_role: str) -> Optional[str]:
    key = " ".join((raw_role or "Teacher").strip().lower().split())
    return _FACULTY_ROLE_MAP.get(key)


@router.post("/faculty/bulk-preview")
def admin_bulk_preview_faculty(
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """
    Stage 1: Dry-run validation of faculty/staff rows without writing to DB.
    Validates required fields, email format/uniqueness, phone numbers, roles,
    class/section assignments, ClassTeacher conflicts, and active Staff Quota.
    """
    rows = payload.get("rows", [])
    if not rows:
        raise HTTPException(status_code=400, detail="No rows provided for validation")

    # Fetch active Staff Subscription Quota
    sub = db.query(SubscriptionPlanDB).filter(
        SubscriptionPlanDB.school_id == user.school_id
    ).first()
    max_staff = sub.max_staff if sub else PLAN_QUOTAS["starter"]["max_staff"]
    current_staff = db.query(UserDB).filter(
        UserDB.school_id == user.school_id,
        UserDB.role != "Parent",
        UserDB.is_active == True,
        UserDB.deleted_at.is_(None),
    ).count()
    available_slots = max(0, max_staff - current_staff)

    existing_users_by_email = {
        u.email.lower(): u
        for u in db.query(UserDB).filter(UserDB.email.isnot(None)).all()
    }
    existing_class_teachers = {
        (str(a.grade).strip().upper(), str(a.section).strip().upper())
        for a in db.query(TeacherAssignmentDB).filter(
            TeacherAssignmentDB.school_id == user.school_id,
            func.lower(TeacherAssignmentDB.role_type) == "classteacher",
        ).all()
    }

    seen_in_batch = set()
    batch_class_teachers = set()
    valid_rows = []
    errors = []

    school_obj = db.query(SchoolDB).filter(SchoolDB.id == user.school_id).first()
    default_ay = (school_obj.academic_year if school_obj and school_obj.academic_year else "2025-26")
    school_levels = ensure_default_curriculum_levels(db, user.school_id)
    levels_by_code = {l.level_code.upper(): l for l in school_levels}
    levels_by_name = {l.name.strip().lower(): l for l in school_levels}
    subjects_by_name = {
        " ".join(s.name.strip().split()).lower(): s
        for s in db.query(Subject).filter(Subject.school_id == user.school_id, Subject.is_active == True).all()
    }

    for idx, row in enumerate(rows):
        row_num = idx + 1
        # Strip BOM if any key still has it
        clean_row = {str(k).lstrip("\ufeff").strip().lower(): v for k, v in (row or {}).items()}
        raw_name = str(clean_row.get("full_name") or clean_row.get("name") or "").strip()
        raw_email = str(clean_row.get("email") or "").strip().lower()
        raw_phone = str(clean_row.get("phone") or clean_row.get("contact") or clean_row.get("mobile") or "").strip()
        raw_role = str(clean_row.get("role") or clean_row.get("designation") or "Teacher").strip()
        assigned_grade = str(clean_row.get("assigned_grade") or clean_row.get("grade") or "").strip()
        assigned_section = str(clean_row.get("assigned_section") or clean_row.get("section") or "").strip().upper()
        subject_name = " ".join(str(clean_row.get("subject_name") or clean_row.get("subject") or "").strip().split())
        raw_level = str(clean_row.get("curriculum_level") or clean_row.get("level") or "").strip()
        row_ay = str(clean_row.get("academic_year") or default_ay).strip() or default_ay

        field_errors = []

        # Validate Name
        try:
            full_name = validate_full_name(raw_name, field_name="Faculty Full Name")
        except HTTPException as he:
            field_errors.append({"field": "full_name", "reason": he.detail})
            full_name = raw_name

        # Validate Email
        email = raw_email
        if not raw_email:
            field_errors.append({"field": "email", "reason": "Email address is required"})
        else:
            try:
                email = validate_email(raw_email, field_name="Faculty Email")
                if email in existing_users_by_email:
                    existing_u = existing_users_by_email[email]
                    if str(existing_u.school_id) != str(user.school_id):
                        field_errors.append({"field": "email", "reason": f"Email '{email}' belongs to another institution"})
                    elif not existing_u.is_active or existing_u.deleted_at is not None:
                        field_errors.append({"field": "email", "reason": f"Email '{email}' belongs to a deactivated staff account; reactivate it in Staff & Permissions instead"})
                    else:
                        field_errors.append({"field": "email", "reason": f"Email '{email}' is already registered in your school"})
                elif email in seen_in_batch:
                    field_errors.append({"field": "email", "reason": f"Duplicate email '{email}' in this import file"})
                else:
                    seen_in_batch.add(email)
            except HTTPException as he:
                field_errors.append({"field": "email", "reason": he.detail})

        # Validate Phone
        phone = None
        if raw_phone:
            try:
                phone = validate_phone(raw_phone, required=True, field_name="Contact Number")
            except HTTPException as he:
                field_errors.append({"field": "phone", "reason": he.detail})

        # Validate Role
        role = _normalize_faculty_role(raw_role)
        if not role:
            field_errors.append({
                "field": "role",
                "reason": f"Unsupported role '{raw_role}'. Allowed: Teacher, ClassTeacher, SubjectTeacher, Staff, Accountant, Librarian, Counselor, Admin, Principal",
            })
            role = "Teacher"

        # Validate Class / Section
        if bool(assigned_grade) != bool(assigned_section):
            field_errors.append({
                "field": "assigned_grade" if not assigned_grade else "assigned_section",
                "reason": "Both assigned_grade and assigned_section must be provided together",
            })
        elif assigned_grade and assigned_section:
            if not assigned_grade.replace("-", "").isalnum() or len(assigned_grade) > 10:
                field_errors.append({"field": "assigned_grade", "reason": f"Invalid grade '{assigned_grade}'"})
            if not assigned_section.isalnum() or len(assigned_section) > 10:
                field_errors.append({"field": "assigned_section", "reason": f"Invalid section '{assigned_section}'"})
            if role == "ClassTeacher":
                cls_key = (assigned_grade.upper(), assigned_section.upper())
                if cls_key in existing_class_teachers or cls_key in batch_class_teachers:
                    field_errors.append({
                        "field": "assigned_grade",
                        "reason": f"Class {assigned_grade}-{assigned_section} already has an active ClassTeacher assigned",
                    })
                else:
                    batch_class_teachers.add(cls_key)

        # Validate Curriculum Level & Subject Applicability (if provided)
        resolved_level_id = None
        resolved_level_code = None
        if raw_level:
            lvl_match = levels_by_code.get(raw_level.upper()) or levels_by_name.get(raw_level.lower())
            if not lvl_match:
                field_errors.append({
                    "field": "curriculum_level",
                    "reason": f"Unknown curriculum level '{raw_level}' for this school",
                })
            else:
                resolved_level_id = str(lvl_match.id)
                resolved_level_code = lvl_match.level_code
                if assigned_grade:
                    lvl_grades = [g.upper() for g in lvl_match.get_grades()]
                    if lvl_grades and assigned_grade.upper() not in lvl_grades:
                        field_errors.append({
                            "field": "assigned_grade",
                            "reason": f"Class '{assigned_grade}' does not belong to curriculum level '{lvl_match.name}'",
                        })
        elif assigned_grade:
            for l in school_levels:
                if assigned_grade.upper() in [g.upper() for g in l.get_grades()]:
                    resolved_level_id = str(l.id)
                    resolved_level_code = l.level_code
                    break

        if subject_name and assigned_grade:
            existing_subj = subjects_by_name.get(subject_name.lower())
            if existing_subj and not _is_subject_applicable(existing_subj, assigned_grade, resolved_level_code):
                field_errors.append({
                    "field": "subject_name",
                    "reason": f"Subject '{existing_subj.name}' is not applicable to Class {assigned_grade}",
                })

        if field_errors:
            errors.append({
                "row": row_num,
                "name": raw_name or "N/A",
                "email": raw_email or "N/A",
                "field_errors": field_errors,
                "errors": [f"{fe['field']}: {fe['reason']}" for fe in field_errors],
            })
        else:
            valid_rows.append({
                "full_name": full_name,
                "email": email,
                "phone": phone,
                "role": role,
                "assigned_grade": assigned_grade or None,
                "assigned_section": assigned_section or None,
                "subject_name": subject_name or None,
                "curriculum_level_id": resolved_level_id,
                "academic_year": row_ay,
            })

    return {
        "total_rows": len(rows),
        "valid_count": len(valid_rows),
        "error_count": len(errors),
        "max_staff": max_staff,
        "current_staff": current_staff,
        "available_slots": available_slots,
        "exceeds_quota": len(valid_rows) > available_slots,
        "valid_rows": valid_rows,
        "errors": errors,
    }


@router.post("/faculty/bulk-commit")
def admin_bulk_commit_faculty(
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """
    Stage 2: Transactional commit of validated faculty & staff.
    Creates UserDB accounts, default credentials, and optional class/subject assignments.
    """
    valid_rows = payload.get("rows", [])
    if not valid_rows:
        raise HTTPException(status_code=400, detail="No valid rows provided for commit")

    # Staff Quota Enforcement
    sub = db.query(SubscriptionPlanDB).filter(
        SubscriptionPlanDB.school_id == user.school_id
    ).first()
    max_staff = sub.max_staff if sub else PLAN_QUOTAS["starter"]["max_staff"]
    current_staff = db.query(UserDB).filter(
        UserDB.school_id == user.school_id,
        UserDB.role != "Parent",
        UserDB.is_active == True,
        UserDB.deleted_at.is_(None),
    ).count()

    if current_staff + len(valid_rows) > max_staff:
        raise HTTPException(
            status_code=403,
            detail=f"Staff limit exceeded. Adding {len(valid_rows)} faculty would exceed your limit ({current_staff + len(valid_rows)}/{max_staff}).",
        )

    inserted_count = 0
    skipped_count = 0
    assigned_count = 0
    created_creds = []

    try:
        for r in valid_rows:
            clean_email = (r.get("email") or "").strip().lower()
            if not clean_email:
                skipped_count += 1
                continue
            existing_u = db.query(UserDB).filter(func.lower(UserDB.email) == clean_email).first()
            if existing_u:
                skipped_count += 1
                continue

            role = r.get("role") or "Teacher"
            default_pass = "Faculty@123"
            new_u = _create_faculty_user(
                db=db,
                school_id=user.school_id,
                full_name=r["full_name"],
                email=clean_email,
                phone=r.get("phone"),
                role=role,
                password=default_pass,
            )
            inserted_count += 1

            created_creds.append({
                "id": str(new_u.id),
                "name": new_u.full_name,
                "email": new_u.email,
                "phone": new_u.phone or "N/A",
                "role": new_u.role,
                "initial_password": default_pass,
            })

            # Optional Class and Subject Assignment
            assigned_grade = r.get("assigned_grade")
            assigned_section = r.get("assigned_section")
            subject_name = r.get("subject_name")

            if assigned_grade and assigned_section:
                sub_id = None
                if subject_name:
                    clean_subj = " ".join(subject_name.strip().split())
                    subj = db.query(Subject).filter(
                        Subject.school_id == user.school_id,
                        func.lower(func.trim(Subject.name)) == clean_subj.lower(),
                    ).first()
                    if not subj:
                        subj = Subject(
                            school_id=user.school_id,
                            name=clean_subj.title(),
                            code=clean_subj.replace(" ", "")[:4].upper(),
                        )
                        db.add(subj)
                        db.flush()
                    sub_id = subj.id

                role_t = "ClassTeacher" if role.lower() == "classteacher" else "SubjectTeacher"
                row_ay = r.get("academic_year") or "2025-26"
                existing_assign = db.query(TeacherAssignmentDB).filter(
                    TeacherAssignmentDB.school_id == user.school_id,
                    TeacherAssignmentDB.academic_year == row_ay,
                    TeacherAssignmentDB.teacher_user_id == new_u.id,
                    TeacherAssignmentDB.grade == assigned_grade,
                    TeacherAssignmentDB.section == assigned_section,
                    TeacherAssignmentDB.role_type == role_t,
                    TeacherAssignmentDB.subject_id == sub_id,
                    TeacherAssignmentDB.is_active == True,
                ).first()
                if not existing_assign:
                    assignment = TeacherAssignmentDB(
                        school_id=user.school_id,
                        academic_year=row_ay,
                        teacher_user_id=new_u.id,
                        curriculum_level_id=r.get("curriculum_level_id"),
                        grade=assigned_grade,
                        section=assigned_section,
                        role_type=role_t,
                        subject_id=sub_id,
                        is_active=True,
                    )
                    db.add(assignment)
                    assigned_count += 1

        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Database commit failed: {str(e)}")

    return {
        "status": "ok",
        "inserted_faculty": inserted_count,
        "skipped_count": skipped_count,
        "failed_count": 0,
        "assigned_classes": assigned_count,
        "credentials": created_creds,
        "message": f"Successfully enrolled {inserted_count} faculty member(s)"
        + (f" ({skipped_count} skipped)" if skipped_count else "")
        + f" ({assigned_count} class/subject assignment(s) created)!",
    }



# ─────────────────────────────────────────
# Exams Management CRUD
# ─────────────────────────────────────────
@router.get("/exams")
def admin_list_exams(
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    rows = db.query(Exam).filter(Exam.school_id == user.school_id).order_by(Exam.date.desc()).all()
    return [
        {
            "id": str(e.id),
            "name": e.name,
            "term": e.term,
            "grade": e.grade,
            "date": e.date.isoformat() if e.date else None,
            "total_marks": e.total_marks,
            "exam_type": e.exam_type,
            "is_published": e.is_published,
        }
        for e in rows
    ]


@router.post("/exams")
def admin_create_exam(
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    name = (payload.get("name") or "").strip()
    term = (payload.get("term") or "Term 1").strip()
    grade = (payload.get("grade") or "10").strip()
    date_str = payload.get("date")
    total_marks = float(payload.get("total_marks") or 100.0)
    exam_type = payload.get("exam_type") or "Term Exam"

    if not name or not date_str:
        raise HTTPException(status_code=400, detail="Name and Date are required")

    try:
        ex_date = date.fromisoformat(date_str)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid date format (YYYY-MM-DD)")

    ex = Exam(
        school_id=user.school_id,
        name=name,
        term=term,
        grade=grade,
        date=ex_date,
        total_marks=total_marks,
        exam_type=exam_type,
        is_published=True,
    )
    db.add(ex)
    db.commit()
    db.refresh(ex)

    return {
        "status": "ok",
        "exam": {
            "id": str(ex.id),
            "name": ex.name,
            "term": ex.term,
            "total_marks": ex.total_marks,
        },
    }


# ─────────────────────────────────────────
# Curriculum Levels CRUD (Phase 4)
# ─────────────────────────────────────────
def _serialize_level(lvl: CurriculumLevelDB) -> dict:
    return {
        "id": str(lvl.id),
        "level_code": lvl.level_code,
        "name": lvl.name,
        "description": lvl.description,
        "applicable_grades": lvl.get_grades(),
        "streams": lvl.get_streams(),
        "sort_order": lvl.sort_order,
        "is_active": bool(lvl.is_active),
    }


def _serialize_subject(s: Subject) -> dict:
    levels = s.get_applicable_levels()
    grades = s.get_applicable_grades()
    streams = s.get_applicable_streams()
    return {
        "id": str(s.id),
        "name": s.name,
        "code": s.code,
        "sort_order": s.sort_order,
        "applicable_levels": levels,
        "applicable_grades": grades,
        "applicable_streams": streams,
        "subject_type": (s.subject_type or "core").lower(),
        "is_active": bool(s.is_active) if s.is_active is not None else True,
        "creation_source": getattr(s, "creation_source", None) or "manual",
        "review_status": getattr(s, "review_status", None) or "reviewed",
        "needs_configuration": len(levels) == 0 and len(grades) == 0,
    }


def _is_subject_applicable(subj: Subject, grade: str, level_code: Optional[str] = None, stream: Optional[str] = None) -> bool:
    """Check if a subject applies to the given grade/level/stream. Unconfigured legacy subjects remain compatible."""
    grades = [g.strip().upper() for g in subj.get_applicable_grades()]
    levels = [l.strip().upper() for l in subj.get_applicable_levels()]
    streams = [st.strip().lower() for st in subj.get_applicable_streams()]

    g_norm = str(grade or "").strip().upper()
    if grades:
        if g_norm not in grades:
            return False
    elif levels and level_code:
        if str(level_code).strip().upper() not in levels:
            return False

    if stream and streams:
        if str(stream).strip().lower() not in streams:
            return False

    return True


@router.get("/curriculum-levels")
def admin_list_curriculum_levels(
    include_inactive: bool = False,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    """List school-specific curriculum levels (auto-seeding defaults on first access)."""
    ensure_default_curriculum_levels(db, user.school_id)
    q = db.query(CurriculumLevelDB).filter(CurriculumLevelDB.school_id == user.school_id)
    if not include_inactive:
        q = q.filter(CurriculumLevelDB.is_active == True)
    rows = q.order_by(CurriculumLevelDB.sort_order.asc(), CurriculumLevelDB.name.asc()).all()
    return [_serialize_level(l) for l in rows]


@router.post("/curriculum-levels")
def admin_create_curriculum_level(
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    name = (payload.get("name") or "").strip()
    level_code = (payload.get("level_code") or "").strip().upper() or name.upper().replace(" ", "_")[:30]
    if not name or not level_code:
        raise HTTPException(status_code=400, detail="Level name and code are required")

    existing = db.query(CurriculumLevelDB).filter(
        CurriculumLevelDB.school_id == user.school_id,
        func.upper(CurriculumLevelDB.level_code) == level_code,
    ).first()
    if existing:
        raise HTTPException(status_code=409, detail=f"Curriculum level code '{level_code}' already exists")

    grades = [str(g).strip() for g in (payload.get("applicable_grades") or []) if str(g).strip()]
    streams = [str(s).strip() for s in (payload.get("streams") or []) if str(s).strip()]

    lvl = CurriculumLevelDB(
        school_id=user.school_id,
        level_code=level_code,
        name=name,
        description=(payload.get("description") or "").strip() or None,
        applicable_grades_json=json.dumps(grades),
        streams_json=json.dumps(streams),
        sort_order=int(payload.get("sort_order") or 10),
        is_active=bool(payload.get("is_active", True)),
    )
    db.add(lvl)
    db.commit()
    db.refresh(lvl)
    return {"status": "ok", "level": _serialize_level(lvl)}


@router.put("/curriculum-levels/{level_id}")
def admin_update_curriculum_level(
    level_id: str,
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    lvl = db.query(CurriculumLevelDB).filter(
        CurriculumLevelDB.id == level_id,
        CurriculumLevelDB.school_id == user.school_id,
    ).first()
    if not lvl:
        raise HTTPException(status_code=404, detail="Curriculum level not found")

    if "name" in payload and payload["name"]:
        lvl.name = payload["name"].strip()
    if "description" in payload:
        lvl.description = (payload["description"] or "").strip() or None
    if "applicable_grades" in payload:
        grades = [str(g).strip() for g in (payload["applicable_grades"] or []) if str(g).strip()]
        lvl.applicable_grades_json = json.dumps(grades)
    if "streams" in payload:
        streams = [str(s).strip() for s in (payload["streams"] or []) if str(s).strip()]
        lvl.streams_json = json.dumps(streams)
    if "sort_order" in payload:
        lvl.sort_order = int(payload["sort_order"])
    if "is_active" in payload:
        lvl.is_active = bool(payload["is_active"])
    lvl.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(lvl)
    return {"status": "ok", "level": _serialize_level(lvl)}


@router.delete("/curriculum-levels/{level_id}")
def admin_delete_curriculum_level(
    level_id: str,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    lvl = db.query(CurriculumLevelDB).filter(
        CurriculumLevelDB.id == level_id,
        CurriculumLevelDB.school_id == user.school_id,
    ).first()
    if not lvl:
        raise HTTPException(status_code=404, detail="Curriculum level not found")
    lvl.is_active = False
    lvl.updated_at = datetime.now(timezone.utc)
    db.commit()
    return {"status": "ok", "message": f"Curriculum level '{lvl.name}' deactivated"}


# ─────────────────────────────────────────
# Subjects Management CRUD
# ─────────────────────────────────────────
@router.get("/subjects")
def admin_list_subjects(
    level_code: Optional[str] = None,
    grade: Optional[str] = None,
    stream: Optional[str] = None,
    include_inactive: bool = False,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    q = db.query(Subject).filter(Subject.school_id == user.school_id)
    if not include_inactive:
        q = q.filter(Subject.is_active == True)
    rows = q.order_by(Subject.sort_order.asc(), Subject.name.asc()).all()

    result = []
    for s in rows:
        if grade or level_code or stream:
            # When filtering for a specific class/level, exclude subjects that explicitly do not match
            s_grades = [g.upper() for g in s.get_applicable_grades()]
            s_levels = [l.upper() for l in s.get_applicable_levels()]
            s_streams = [st.lower() for st in s.get_applicable_streams()]
            if grade:
                g_u = grade.strip().upper()
                if s_grades and g_u not in s_grades:
                    continue
                if not s_grades and s_levels and level_code and level_code.strip().upper() not in s_levels:
                    continue
            elif level_code and s_levels and level_code.strip().upper() not in s_levels:
                continue
            if stream and s_streams and stream.strip().lower() not in s_streams:
                continue
        result.append(_serialize_subject(s))
    return result


@router.post("/subjects")
def admin_create_subject(
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    name = " ".join((payload.get("name") or "").strip().split())
    code = (payload.get("code") or "").strip() or None
    sort_order = int(payload.get("sort_order") or 0)
    subject_type = (payload.get("subject_type") or "core").strip().lower()
    if subject_type not in ("core", "elective"):
        raise HTTPException(status_code=400, detail="subject_type must be 'core' or 'elective'")

    if not name:
        raise HTTPException(status_code=400, detail="Subject name is required")

    dup = db.query(Subject).filter(
        Subject.school_id == user.school_id,
        func.lower(func.trim(Subject.name)) == name.lower(),
    ).first()
    if dup:
        raise HTTPException(status_code=409, detail=f"Subject '{dup.name}' already exists in your school")

    levels = [str(l).strip().upper() for l in (payload.get("applicable_levels") or []) if str(l).strip()]
    grades = [str(g).strip() for g in (payload.get("applicable_grades") or []) if str(g).strip()]
    streams = [str(st).strip() for st in (payload.get("applicable_streams") or []) if str(st).strip()]

    sub = Subject(
        school_id=user.school_id,
        name=name,
        code=code,
        sort_order=sort_order,
        applicable_levels_json=json.dumps(levels) if levels else None,
        applicable_grades_json=json.dumps(grades) if grades else None,
        applicable_streams_json=json.dumps(streams) if streams else None,
        subject_type=subject_type,
        is_active=bool(payload.get("is_active", True)),
    )
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return {"status": "ok", "subject": _serialize_subject(sub)}


# ─────────────────────────────────────────
# Teacher ↔ Class & Subject Assignments
# ─────────────────────────────────────────
def _validate_and_resolve_assignment(
    db: Session,
    school_id,
    payload: dict,
    exclude_assignment_id: Optional[str] = None,
) -> dict:
    """Validate teacher, academic year, level, class, section, subject applicability, and uniqueness."""
    teacher_user_id = payload.get("teacher_user_id") or payload.get("teacher_id")
    grade = str(payload.get("grade") or "").strip()
    section = str(payload.get("section") or "").strip().upper()
    role_type = (payload.get("role_type") or "ClassTeacher").strip()
    stream = (payload.get("stream") or "").strip() or None
    subject_id = payload.get("subject_id") or None
    curriculum_level_id = payload.get("curriculum_level_id") or None
    allow_override = bool(payload.get("allow_override", False))

    school = db.query(SchoolDB).filter(SchoolDB.id == school_id).first()
    academic_year = (payload.get("academic_year") or (school.academic_year if school else None) or "2025-26").strip()

    if not teacher_user_id or not grade or not section:
        raise HTTPException(status_code=400, detail="Teacher, grade, and section are required")

    allowed_role_types = {"ClassTeacher", "SubjectTeacher", "AttendanceManager"}
    if role_type not in allowed_role_types:
        raise HTTPException(status_code=400, detail=f"Invalid assignment role_type '{role_type}'. Allowed: {', '.join(sorted(allowed_role_types))}")

    teacher = db.query(UserDB).filter(
        UserDB.id == teacher_user_id,
        UserDB.school_id == school_id,
        UserDB.is_active == True,
        UserDB.deleted_at.is_(None),
    ).first()
    if not teacher:
        raise HTTPException(status_code=404, detail="Active faculty member not found in your school")

    # Resolve or validate curriculum level
    levels = ensure_default_curriculum_levels(db, school_id)
    lvl_obj = None
    if curriculum_level_id:
        lvl_obj = db.query(CurriculumLevelDB).filter(
            CurriculumLevelDB.id == curriculum_level_id,
            CurriculumLevelDB.school_id == school_id,
            CurriculumLevelDB.is_active == True,
        ).first()
        if not lvl_obj:
            raise HTTPException(status_code=404, detail="Curriculum level not found in your school")
        lvl_grades = [g.upper() for g in lvl_obj.get_grades()]
        if lvl_grades and grade.upper() not in lvl_grades:
            raise HTTPException(status_code=400, detail=f"Class '{grade}' does not belong to {lvl_obj.name}")
    else:
        for l in levels:
            if grade.upper() in [g.upper() for g in l.get_grades()]:
                lvl_obj = l
                break

    if stream and lvl_obj:
        lvl_streams = [s.lower() for s in lvl_obj.get_streams()]
        if lvl_streams and stream.lower() not in lvl_streams:
            raise HTTPException(status_code=400, detail=f"Stream '{stream}' is not configured for {lvl_obj.name}")

    # Validate subject for SubjectTeacher (or if subject_id is supplied)
    subj_obj = None
    if role_type == "SubjectTeacher" and not subject_id:
        raise HTTPException(status_code=400, detail="Subject selection is required for SubjectTeacher assignments")

    if subject_id:
        subj_obj = db.query(Subject).filter(
            Subject.id == subject_id,
            Subject.school_id == school_id,
            Subject.is_active == True,
        ).first()
        if not subj_obj:
            raise HTTPException(status_code=404, detail="Active subject not found in your school")

        lvl_code = lvl_obj.level_code if lvl_obj else None
        if not allow_override and not _is_subject_applicable(subj_obj, grade, lvl_code, stream):
            raise HTTPException(
                status_code=400,
                detail=f"Subject '{subj_obj.name}' is not applicable to Class {grade}" + (f" ({stream})" if stream else ""),
            )

    # Duplicate check (handles NULL subject_id explicitly for SQLite)
    dup_q = db.query(TeacherAssignmentDB).filter(
        TeacherAssignmentDB.school_id == school_id,
        TeacherAssignmentDB.academic_year == academic_year,
        TeacherAssignmentDB.teacher_user_id == teacher.id,
        TeacherAssignmentDB.grade == grade,
        TeacherAssignmentDB.section == section,
        TeacherAssignmentDB.role_type == role_type,
        TeacherAssignmentDB.is_active == True,
    )
    if subj_obj:
        dup_q = dup_q.filter(TeacherAssignmentDB.subject_id == subj_obj.id)
    else:
        dup_q = dup_q.filter(TeacherAssignmentDB.subject_id.is_(None))
    if exclude_assignment_id:
        dup_q = dup_q.filter(TeacherAssignmentDB.id != exclude_assignment_id)
    if dup_q.first():
        raise HTTPException(
            status_code=409,
            detail=f"Duplicate assignment: {teacher.full_name} already has {role_type} for Class {grade}-{section}" + (f" ({subj_obj.name})" if subj_obj else "") + f" in {academic_year}",
        )

    return {
        "teacher": teacher,
        "academic_year": academic_year,
        "level": lvl_obj,
        "grade": grade,
        "section": section,
        "stream": stream,
        "role_type": role_type,
        "subject": subj_obj,
    }


@router.get("/mappings/teacher-assignments")
def admin_list_teacher_assignments(
    academic_year: Optional[str] = None,
    teacher_id: Optional[str] = None,
    grade: Optional[str] = None,
    section: Optional[str] = None,
    include_inactive: bool = False,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    q = (
        db.query(TeacherAssignmentDB, UserDB)
        .join(UserDB, TeacherAssignmentDB.teacher_user_id == UserDB.id)
        .filter(
            TeacherAssignmentDB.school_id == user.school_id,
            UserDB.is_active == True,
            UserDB.deleted_at.is_(None),
        )
    )
    if not include_inactive:
        q = q.filter(TeacherAssignmentDB.is_active == True)
    if academic_year:
        q = q.filter(TeacherAssignmentDB.academic_year == academic_year.strip())
    if teacher_id:
        q = q.filter(TeacherAssignmentDB.teacher_user_id == teacher_id)
    if grade:
        q = q.filter(TeacherAssignmentDB.grade == grade.strip())
    if section:
        q = q.filter(TeacherAssignmentDB.section == section.strip().upper())

    rows = q.order_by(TeacherAssignmentDB.academic_year.desc(), TeacherAssignmentDB.grade.asc(), TeacherAssignmentDB.section.asc()).all()
    subj_ids = {a.subject_id for a, _ in rows if a.subject_id}
    lvl_ids = {a.curriculum_level_id for a, _ in rows if a.curriculum_level_id}
    subj_map = {str(s.id): s for s in db.query(Subject).filter(Subject.id.in_(subj_ids)).all()} if subj_ids else {}
    lvl_map = {str(l.id): l for l in db.query(CurriculumLevelDB).filter(CurriculumLevelDB.id.in_(lvl_ids)).all()} if lvl_ids else {}

    out = []
    for a, u in rows:
        s_obj = subj_map.get(str(a.subject_id)) if a.subject_id else None
        l_obj = lvl_map.get(str(a.curriculum_level_id)) if a.curriculum_level_id else None
        out.append({
            "id": str(a.id),
            "academic_year": a.academic_year or "2025-26",
            "teacher_id": str(a.teacher_user_id),
            "teacher_name": u.full_name,
            "teacher_email": u.email,
            "curriculum_level_id": str(a.curriculum_level_id) if a.curriculum_level_id else None,
            "level_code": l_obj.level_code if l_obj else None,
            "level_name": l_obj.name if l_obj else None,
            "grade": a.grade,
            "section": a.section,
            "stream": a.stream,
            "role_type": a.role_type,
            "subject_id": str(a.subject_id) if a.subject_id else None,
            "subject_name": s_obj.name if s_obj else None,
            "subject_code": s_obj.code if s_obj else None,
            "is_active": bool(a.is_active),
        })
    return out


def _deactivate_previous_class_teachers(
    db: Session,
    school_id,
    academic_year: str,
    grade: str,
    section: str,
    new_teacher_id,
    exclude_assignment_id: Optional[str] = None,
) -> int:
    """Remove/deactivate any previous active ClassTeacher for the same class-section in this academic year."""
    q = db.query(TeacherAssignmentDB).filter(
        TeacherAssignmentDB.school_id == school_id,
        TeacherAssignmentDB.academic_year == academic_year,
        TeacherAssignmentDB.grade == grade,
        TeacherAssignmentDB.section == section,
        TeacherAssignmentDB.role_type == "ClassTeacher",
        TeacherAssignmentDB.is_active == True,
        TeacherAssignmentDB.teacher_user_id != new_teacher_id,
    )
    if exclude_assignment_id:
        q = q.filter(TeacherAssignmentDB.id != exclude_assignment_id)
    prev_rows = q.all()
    now_utc = datetime.now(timezone.utc)
    for row in prev_rows:
        row.is_active = False
        row.updated_at = now_utc
    return len(prev_rows)


@router.post("/mappings/teacher-assignments")
def admin_assign_teacher(
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    resolved = _validate_and_resolve_assignment(db, user.school_id, payload)
    replaced_count = 0
    if resolved["role_type"] == "ClassTeacher":
        replaced_count = _deactivate_previous_class_teachers(
            db,
            user.school_id,
            resolved["academic_year"],
            resolved["grade"],
            resolved["section"],
            resolved["teacher"].id,
        )
    assign = TeacherAssignmentDB(
        school_id=user.school_id,
        academic_year=resolved["academic_year"],
        teacher_user_id=resolved["teacher"].id,
        curriculum_level_id=resolved["level"].id if resolved["level"] else None,
        grade=resolved["grade"],
        section=resolved["section"],
        stream=resolved["stream"],
        role_type=resolved["role_type"],
        subject_id=resolved["subject"].id if resolved["subject"] else None,
        is_active=True,
    )
    db.add(assign)
    db.commit()
    db.refresh(assign)
    return {
        "status": "ok",
        "message": "Teacher assigned successfully",
        "assignment": {
            "id": str(assign.id),
            "academic_year": assign.academic_year,
            "teacher_id": str(assign.teacher_user_id),
            "teacher_name": resolved["teacher"].full_name,
            "curriculum_level_id": str(assign.curriculum_level_id) if assign.curriculum_level_id else None,
            "level_name": resolved["level"].name if resolved["level"] else None,
            "grade": assign.grade,
            "section": assign.section,
            "stream": assign.stream,
            "role_type": assign.role_type,
            "subject_id": str(assign.subject_id) if assign.subject_id else None,
            "subject_name": resolved["subject"].name if resolved["subject"] else None,
        },
    }


@router.put("/mappings/teacher-assignments/{assignment_id}")
def admin_update_teacher_assignment(
    assignment_id: str,
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    assign = db.query(TeacherAssignmentDB).filter(
        TeacherAssignmentDB.id == assignment_id,
        TeacherAssignmentDB.school_id == user.school_id,
    ).first()
    if not assign:
        raise HTTPException(status_code=404, detail="Assignment not found")

    merged = {
        "teacher_user_id": payload.get("teacher_user_id", str(assign.teacher_user_id)),
        "academic_year": payload.get("academic_year", assign.academic_year),
        "curriculum_level_id": payload.get("curriculum_level_id", str(assign.curriculum_level_id) if assign.curriculum_level_id else None),
        "grade": payload.get("grade", assign.grade),
        "section": payload.get("section", assign.section),
        "stream": payload.get("stream", assign.stream),
        "role_type": payload.get("role_type", assign.role_type),
        "subject_id": payload.get("subject_id", str(assign.subject_id) if assign.subject_id else None),
        "allow_override": payload.get("allow_override", False),
    }
    resolved = _validate_and_resolve_assignment(db, user.school_id, merged, exclude_assignment_id=assignment_id)
    if resolved["role_type"] == "ClassTeacher":
        _deactivate_previous_class_teachers(
            db,
            user.school_id,
            resolved["academic_year"],
            resolved["grade"],
            resolved["section"],
            resolved["teacher"].id,
            exclude_assignment_id=assignment_id,
        )

    assign.academic_year = resolved["academic_year"]
    assign.teacher_user_id = resolved["teacher"].id
    assign.curriculum_level_id = resolved["level"].id if resolved["level"] else None
    assign.grade = resolved["grade"]
    assign.section = resolved["section"]
    assign.stream = resolved["stream"]
    assign.role_type = resolved["role_type"]
    assign.subject_id = resolved["subject"].id if resolved["subject"] else None
    if "is_active" in payload:
        assign.is_active = bool(payload["is_active"])
    assign.updated_at = datetime.now(timezone.utc)
    db.commit()
    return {"status": "ok", "message": "Teacher assignment updated successfully"}


@router.get("/curriculum-structure")
def admin_get_curriculum_structure(
    academic_year: Optional[str] = None,
    subject_id: Optional[str] = None,
    user=Depends(require_role(["Admin", "Teacher", "ClassTeacher", "SubjectTeacher"])),
    db: Session = Depends(get_db),
):
    """
    Return school-specific curriculum levels with actual configured classes and sections
    for the selected academic year, optionally filtered to those eligible for a subject.
    """
    from models.timetable_db import TimetableSlotDB

    school = db.query(SchoolDB).filter(SchoolDB.id == user.school_id).first()
    ay = (academic_year or (school.academic_year if school and school.academic_year else "2025-26")).strip()
    levels = ensure_default_curriculum_levels(db, user.school_id)
    active_levels = [l for l in levels if l.is_active]

    subj_obj = None
    if subject_id:
        subj_obj = db.query(Subject).filter(
            Subject.id == subject_id,
            Subject.school_id == user.school_id,
            Subject.is_active == True,
        ).first()
        if not subj_obj:
            raise HTTPException(status_code=404, detail="Active subject not found in your school")

    # Discover actual (grade, section) pairs configured in this school & academic year
    grade_sections: dict[str, set[str]] = {}
    for g, sec in (
        db.query(StudentDB.grade, StudentDB.section)
        .filter(StudentDB.school_id == user.school_id, StudentDB.is_active == True)
        .distinct()
        .all()
    ):
        if g and sec:
            grade_sections.setdefault(str(g).strip(), set()).add(str(sec).strip().upper())

    for g, sec in (
        db.query(TeacherAssignmentDB.grade, TeacherAssignmentDB.section)
        .filter(
            TeacherAssignmentDB.school_id == user.school_id,
            TeacherAssignmentDB.academic_year == ay,
            TeacherAssignmentDB.is_active == True,
        )
        .distinct()
        .all()
    ):
        if g and sec:
            grade_sections.setdefault(str(g).strip(), set()).add(str(sec).strip().upper())

    for g, sec in (
        db.query(TimetableSlotDB.grade, TimetableSlotDB.section)
        .filter(TimetableSlotDB.school_id == user.school_id)
        .distinct()
        .all()
    ):
        if g and sec:
            grade_sections.setdefault(str(g).strip(), set()).add(str(sec).strip().upper())

    def _grade_sort_key(val: str):
        return (0, int(val)) if val.isdigit() else (1, val)

    structured_levels = []
    for lvl in active_levels:
        lvl_grades = lvl.get_grades()
        lvl_streams = lvl.get_streams()
        if subj_obj:
            s_levels = [x.upper() for x in subj_obj.get_applicable_levels()]
            s_grades = [x.upper() for x in subj_obj.get_applicable_grades()]
            s_streams = [x.lower() for x in subj_obj.get_applicable_streams()]
            if s_levels and lvl.level_code.upper() not in s_levels:
                # Still include if specific applicable_grades overlap this level
                if not s_grades or not any(g.upper() in s_grades for g in lvl_grades):
                    continue
            if s_streams and lvl_streams:
                lvl_streams = [st for st in lvl_streams if st.lower() in s_streams]

        classes_out = []
        for g in sorted(lvl_grades, key=_grade_sort_key):
            if subj_obj and not _is_subject_applicable(subj_obj, g, lvl.level_code):
                continue
            secs = sorted(grade_sections.get(g, set()))
            classes_out.append({
                "grade": g,
                "sections": secs,
                "has_sections": len(secs) > 0,
            })

        if subj_obj and len(classes_out) == 0:
            continue

        structured_levels.append({
            "id": str(lvl.id),
            "level_code": lvl.level_code,
            "name": lvl.name,
            "description": lvl.description,
            "streams": lvl_streams,
            "classes": classes_out,
        })

    return {
        "academic_year": ay,
        "subject": _serialize_subject(subj_obj) if subj_obj else None,
        "levels": structured_levels,
    }


@router.post("/mappings/teacher-assignments/bulk")
def admin_bulk_assign_teacher(
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """
    Transactionally create (and optionally remove) multiple individual teacher-subject-class-section
    assignment rows in a single atomic operation.
    """
    from models.audit_log_db import AuditLogDB

    teacher_user_id = payload.get("teacher_user_id") or payload.get("teacher_id")
    default_role_type = (payload.get("role_type") or "SubjectTeacher").strip()
    school = db.query(SchoolDB).filter(SchoolDB.id == user.school_id).first()
    academic_year = (payload.get("academic_year") or (school.academic_year if school else None) or "2025-26").strip()
    remove_ids = [str(rid) for rid in (payload.get("remove_assignment_ids") or []) if rid]

    if not teacher_user_id:
        raise HTTPException(status_code=400, detail="teacher_user_id is required")

    teacher = db.query(UserDB).filter(
        UserDB.id == teacher_user_id,
        UserDB.school_id == user.school_id,
        UserDB.is_active == True,
        UserDB.deleted_at.is_(None),
    ).first()
    if not teacher:
        raise HTTPException(status_code=404, detail="Active faculty member not found in your school")

    # Normalize items: support either `items` list (multi-subject) or `subject_id` + `combinations`
    raw_items = payload.get("items")
    if raw_items is None:
        combos = payload.get("combinations") or []
        top_subject_id = payload.get("subject_id")
        raw_items = [
            {
                "subject_id": top_subject_id,
                "curriculum_level_id": c.get("curriculum_level_id"),
                "grade": c.get("grade"),
                "section": c.get("section"),
                "stream": c.get("stream"),
                "role_type": c.get("role_type") or default_role_type,
            }
            for c in combos
        ]

    if not raw_items and not remove_ids:
        raise HTTPException(status_code=400, detail="Provide at least one class-section combination or removal")

    # Validate removals belong to this school & teacher
    to_remove = []
    for rid in remove_ids:
        r_obj = db.query(TeacherAssignmentDB).filter(
            TeacherAssignmentDB.id == rid,
            TeacherAssignmentDB.school_id == user.school_id,
            TeacherAssignmentDB.teacher_user_id == teacher.id,
        ).first()
        if not r_obj:
            raise HTTPException(status_code=404, detail=f"Assignment '{rid}' not found for this teacher in your school")
        to_remove.append(r_obj)

    remove_id_set = set(remove_ids)
    validation_errors = []
    resolved_rows = []
    seen_batch_keys = set()
    seen_batch_class_teachers = set()

    for idx, item in enumerate(raw_items):
        item_role = (item.get("role_type") or default_role_type).strip()
        item_payload = {
            "teacher_user_id": str(teacher.id),
            "academic_year": academic_year,
            "curriculum_level_id": item.get("curriculum_level_id"),
            "grade": item.get("grade"),
            "section": item.get("section"),
            "stream": item.get("stream"),
            "role_type": item_role,
            "subject_id": item.get("subject_id"),
            "allow_override": bool(item.get("allow_override", False)),
        }
        try:
            res = _validate_and_resolve_assignment(db, user.school_id, item_payload)
        except HTTPException as he:
            # Allow re-creating if the conflicting row is in remove_assignment_ids
            if he.status_code == 409 and remove_id_set:
                existing_same = db.query(TeacherAssignmentDB).filter(
                    TeacherAssignmentDB.school_id == user.school_id,
                    TeacherAssignmentDB.academic_year == academic_year,
                    TeacherAssignmentDB.teacher_user_id == teacher.id,
                    TeacherAssignmentDB.grade == str(item.get("grade") or "").strip(),
                    TeacherAssignmentDB.section == str(item.get("section") or "").strip().upper(),
                    TeacherAssignmentDB.role_type == item_role,
                    TeacherAssignmentDB.is_active == True,
                ).first()
                if existing_same and str(existing_same.id) in remove_id_set:
                    res = None
                else:
                    validation_errors.append({
                        "index": idx,
                        "grade": item.get("grade"),
                        "section": item.get("section"),
                        "subject_id": item.get("subject_id"),
                        "reason": he.detail,
                    })
                    continue
            else:
                validation_errors.append({
                    "index": idx,
                    "grade": item.get("grade"),
                    "section": item.get("section"),
                    "subject_id": item.get("subject_id"),
                    "reason": he.detail,
                })
                continue

        if res is None:
            continue

        batch_key = (
            academic_year,
            str(teacher.id),
            res["grade"].upper(),
            res["section"].upper(),
            res["role_type"],
            str(res["subject"].id) if res["subject"] else None,
        )
        if batch_key in seen_batch_keys:
            validation_errors.append({
                "index": idx,
                "grade": res["grade"],
                "section": res["section"],
                "subject_id": str(res["subject"].id) if res["subject"] else None,
                "reason": f"Duplicate combination in batch: Class {res['grade']}-{res['section']}",
            })
            continue
        seen_batch_keys.add(batch_key)

        if res["role_type"] == "ClassTeacher":
            ct_key = (res["grade"].upper(), res["section"].upper())
            if ct_key in seen_batch_class_teachers:
                validation_errors.append({
                    "index": idx,
                    "grade": res["grade"],
                    "section": res["section"],
                    "reason": f"Multiple ClassTeacher assignments for Class {res['grade']}-{res['section']} in same batch",
                })
                continue
            existing_ct = db.query(TeacherAssignmentDB).filter(
                TeacherAssignmentDB.school_id == user.school_id,
                TeacherAssignmentDB.academic_year == academic_year,
                TeacherAssignmentDB.grade == res["grade"],
                TeacherAssignmentDB.section == res["section"],
                func.lower(TeacherAssignmentDB.role_type) == "classteacher",
                TeacherAssignmentDB.is_active == True,
            ).first()
            if existing_ct and str(existing_ct.id) not in remove_id_set:
                validation_errors.append({
                    "index": idx,
                    "grade": res["grade"],
                    "section": res["section"],
                    "reason": f"Class {res['grade']}-{res['section']} already has an active ClassTeacher in {academic_year}",
                })
                continue
            seen_batch_class_teachers.add(ct_key)

        resolved_rows.append(res)

    if validation_errors:
        raise HTTPException(
            status_code=400,
            detail={
                "message": f"Bulk assignment validation failed ({len(validation_errors)} error(s)). No changes were saved.",
                "errors": validation_errors,
            },
        )

    created_objs = []
    try:
        for r_obj in to_remove:
            db.delete(r_obj)
        db.flush()

        for res in resolved_rows:
            if res["role_type"] == "ClassTeacher":
                _deactivate_previous_class_teachers(
                    db,
                    user.school_id,
                    res["academic_year"],
                    res["grade"],
                    res["section"],
                    res["teacher"].id,
                )
            assign = TeacherAssignmentDB(
                school_id=user.school_id,
                academic_year=res["academic_year"],
                teacher_user_id=res["teacher"].id,
                curriculum_level_id=res["level"].id if res["level"] else None,
                grade=res["grade"],
                section=res["section"],
                stream=res["stream"],
                role_type=res["role_type"],
                subject_id=res["subject"].id if res["subject"] else None,
                is_active=True,
            )
            db.add(assign)
            created_objs.append((assign, res))

        db.flush()
        db.add(AuditLogDB(
            school_id=user.school_id,
            user_id=user.id,
            user_email=getattr(user, "email", None),
            action="teacher_assignments.bulk_update",
            resource_type="teacher_assignments",
            resource_id=str(teacher.id),
            details={
                "academic_year": academic_year,
                "created_count": len(created_objs),
                "removed_count": len(to_remove),
            },
        ))
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Bulk assignment failed and was rolled back: {str(e)}")

    return {
        "status": "ok",
        "created_count": len(created_objs),
        "removed_count": len(to_remove),
        "message": f"Saved {len(created_objs)} assignment(s)" + (f" and removed {len(to_remove)}" if to_remove else ""),
        "assignments": [
            {
                "id": str(a.id),
                "academic_year": a.academic_year,
                "teacher_id": str(a.teacher_user_id),
                "curriculum_level_id": str(a.curriculum_level_id) if a.curriculum_level_id else None,
                "level_name": res["level"].name if res["level"] else None,
                "grade": a.grade,
                "section": a.section,
                "stream": a.stream,
                "role_type": a.role_type,
                "subject_id": str(a.subject_id) if a.subject_id else None,
                "subject_name": res["subject"].name if res["subject"] else None,
            }
            for a, res in created_objs
        ],
    }


@router.post("/mappings/teacher-assignments/bulk-delete")
def admin_bulk_delete_teacher_assignments(
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Remove multiple selected teacher assignments in one transaction without deleting the teacher account."""
    from models.audit_log_db import AuditLogDB

    ids = [str(x) for x in (payload.get("assignment_ids") or []) if x]
    if not ids:
        raise HTTPException(status_code=400, detail="assignment_ids is required")

    rows = db.query(TeacherAssignmentDB).filter(
        TeacherAssignmentDB.id.in_(ids),
        TeacherAssignmentDB.school_id == user.school_id,
    ).all()
    if len(rows) != len(set(ids)):
        raise HTTPException(status_code=404, detail="One or more assignments were not found in your school")

    for r in rows:
        db.delete(r)
    db.add(AuditLogDB(
        school_id=user.school_id,
        user_id=user.id,
        user_email=getattr(user, "email", None),
        action="teacher_assignments.bulk_delete",
        resource_type="teacher_assignments",
        resource_id=",".join(ids[:5]),
        details={"removed_count": len(rows)},
    ))
    db.commit()
    return {"status": "ok", "removed_count": len(rows), "message": f"Removed {len(rows)} assignment(s)"}




# ─────────────────────────────────────────
# Exam Update / Delete
# ─────────────────────────────────────────
@router.put("/exams/{exam_id}")
def admin_update_exam(
    exam_id: str,
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Update an exam's details."""
    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == user.school_id).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")

    if "name" in payload and payload["name"]:
        exam.name = payload["name"].strip()
    if "term" in payload:
        exam.term = payload["term"]
    if "grade" in payload:
        exam.grade = payload["grade"]
    if "date" in payload:
        exam.date = datetime.strptime(payload["date"], "%Y-%m-%d").date()
    if "total_marks" in payload:
        exam.total_marks = int(payload["total_marks"])
    if "exam_type" in payload:
        exam.exam_type = payload["exam_type"]

    db.commit()
    return {"status": "ok", "message": f"Exam '{exam.name}' updated"}


@router.delete("/exams/{exam_id}")
def admin_delete_exam(
    exam_id: str,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Delete an exam."""
    exam = db.query(Exam).filter(Exam.id == exam_id, Exam.school_id == user.school_id).first()
    if not exam:
        raise HTTPException(status_code=404, detail="Exam not found")
    db.delete(exam)
    db.commit()
    return {"status": "ok", "message": f"Exam '{exam.name}' deleted"}


# ─────────────────────────────────────────
# Subject Update / Delete
# ─────────────────────────────────────────
@router.put("/subjects/{subject_id}")
def admin_update_subject(
    subject_id: str,
    payload: dict,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Update a subject including curriculum level, class, stream applicability, and active status."""
    subj = db.query(Subject).filter(Subject.id == subject_id, Subject.school_id == user.school_id).first()
    if not subj:
        raise HTTPException(status_code=404, detail="Subject not found")

    if "name" in payload and payload["name"]:
        clean_name = " ".join(payload["name"].strip().split())
        dup = db.query(Subject).filter(
            Subject.school_id == user.school_id,
            Subject.id != subj.id,
            func.lower(func.trim(Subject.name)) == clean_name.lower(),
        ).first()
        if dup:
            raise HTTPException(status_code=409, detail=f"Subject '{dup.name}' already exists in your school")
        subj.name = clean_name
    if "code" in payload:
        subj.code = (payload["code"] or "").strip() or None
    if "sort_order" in payload:
        subj.sort_order = int(payload["sort_order"])
    if "subject_type" in payload and payload["subject_type"]:
        stype = str(payload["subject_type"]).strip().lower()
        if stype not in ("core", "elective"):
            raise HTTPException(status_code=400, detail="subject_type must be 'core' or 'elective'")
        subj.subject_type = stype
    if "applicable_levels" in payload:
        levels = [str(l).strip().upper() for l in (payload.get("applicable_levels") or []) if str(l).strip()]
        subj.applicable_levels_json = json.dumps(levels) if levels else None
    if "applicable_grades" in payload:
        grades = [str(g).strip() for g in (payload.get("applicable_grades") or []) if str(g).strip()]
        subj.applicable_grades_json = json.dumps(grades) if grades else None
    if "applicable_streams" in payload:
        streams = [str(st).strip() for st in (payload.get("applicable_streams") or []) if str(st).strip()]
        subj.applicable_streams_json = json.dumps(streams) if streams else None
    if "is_active" in payload:
        subj.is_active = bool(payload["is_active"])
    if "review_status" in payload and payload["review_status"]:
        subj.review_status = str(payload["review_status"]).strip()
    subj.updated_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(subj)
    return {"status": "ok", "message": f"Subject '{subj.name}' updated", "subject": _serialize_subject(subj)}


@router.delete("/subjects/{subject_id}")
def admin_delete_subject(
    subject_id: str,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Delete a subject."""
    subj = db.query(Subject).filter(Subject.id == subject_id, Subject.school_id == user.school_id).first()
    if not subj:
        raise HTTPException(status_code=404, detail="Subject not found")
    db.delete(subj)
    db.commit()
    return {"status": "ok", "message": f"Subject '{subj.name}' deleted"}


# ─────────────────────────────────────────
# Teacher Assignment Delete
# ─────────────────────────────────────────
@router.delete("/mappings/teacher-assignments/{assignment_id}")
def admin_delete_teacher_assignment(
    assignment_id: str,
    user=Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Remove a teacher-class assignment."""
    assign = db.query(TeacherAssignmentDB).filter(
        TeacherAssignmentDB.id == assignment_id,
        TeacherAssignmentDB.school_id == user.school_id,
    ).first()
    if not assign:
        raise HTTPException(status_code=404, detail="Assignment not found")
    db.delete(assign)
    db.commit()
    return {"status": "ok", "message": "Teacher assignment removed"}
