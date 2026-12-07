from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
import logging
import random
import secrets
import hmac
import hashlib
import uuid
from datetime import datetime, timezone, timedelta

logger = logging.getLogger("api.auth")

from sqlalchemy import func
from sqlalchemy.orm import Session
from db.session import SessionLocal
from models.user_db import UserDB
from models.school import SchoolDB
from models.parent_student_db import ParentStudentDB
from models.teacher_assignment_db import TeacherAssignmentDB
from models.student_db import StudentDB
from models.subject import Subject
from models.otp_token_db import OtpTokenDB
from auth.auth_service import verify_password, hash_password, create_access_token, compute_password_version
from auth.dependencies import get_current_user
from core.config import settings
from core.sanitizer import validate_email, validate_phone, validate_full_name, sanitize_text

router = APIRouter()


class LoginRequest(BaseModel):
    email: str
    password: str
    school_id: Optional[str] = None


class ParentRegisterRequest(BaseModel):
    school_id: str
    email: str
    password: str
    full_name: str
    phone: Optional[str] = None


class ParentSendOtpRequest(BaseModel):
    school_id: str
    phone: str


class ParentVerifyOtpRequest(BaseModel):
    school_id: str
    phone: str
    otp: str


class ParentConfirmPrimaryRequest(BaseModel):
    school_id: str
    phone: str
    otp: Optional[str] = None
    confirmation_token: Optional[str] = None
    student_ids: Optional[List[str]] = None


def is_datetime_expired(dt: Optional[datetime]) -> bool:
    """Safe offset-naive and offset-aware datetime expiration check."""
    if not dt:
        return True
    now = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt < now


def save_otp_token(
    db,
    token_type: str,
    identifier: str,
    token: str,
    expires_in_seconds: int = 300,
    short_code: Optional[str] = None,
    school_id: Optional[Any] = None,
    payload: Optional[dict] = None
) -> Optional[OtpTokenDB]:
    """Store or update persistent OTP / reset token in the database."""
    try:
        db.query(OtpTokenDB).filter(
            OtpTokenDB.token_type == token_type,
            OtpTokenDB.identifier == identifier,
            OtpTokenDB.is_used == False
        ).delete()
        entry = OtpTokenDB(
            token_type=token_type,
            identifier=identifier,
            token=token,
            short_code=short_code,
            school_id=school_id,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=expires_in_seconds),
            is_used=False,
            attempts=0,
        )
        if payload:
            entry.payload = payload
        db.add(entry)
        db.commit()
        db.refresh(entry)
        return entry
    except Exception as e:
        logger.warning(f"Error persisting OTP token to DB: {e}")
        return None


def get_active_otp_token(
    db,
    token_type: str,
    identifier: str
) -> Optional[OtpTokenDB]:
    """Retrieve unexpired, unused token from the database."""
    try:
        return db.query(OtpTokenDB).filter(
            OtpTokenDB.token_type == token_type,
            OtpTokenDB.identifier == identifier,
            OtpTokenDB.is_used == False
        ).order_by(OtpTokenDB.created_at.desc()).first()
    except Exception as e:
        logger.warning(f"Error reading OTP token from DB: {e}")
        return None


_superadmin_otps: Dict[str, Dict[str, Any]] = {}


class SuperAdminSendOtpRequest(BaseModel):
    phone: str


class SuperAdminVerifyOtpRequest(BaseModel):
    phone: str
    otp: str


def build_user_payload(db, user: UserDB, school=None) -> dict:
    """Build unified, role-enriched user profile dictionary."""
    if not school and user.school_id:
        school = db.query(SchoolDB).filter(SchoolDB.id == user.school_id).first()

    payload = {
        "id": str(user.id),
        "email": user.email,
        "full_name": user.full_name,
        "role": user.role,
        "school_id": str(user.school_id) if user.school_id else None,
        "school_name": school.name if school else None,
        "phone": user.phone,
        "must_reset_password": getattr(user, "must_reset_password", False),
        "permissions": user.permissions if hasattr(user, "permissions") else {},
    }

    role_lower = (user.role or "").lower()

    # Parent → mapped students
    if role_lower == "parent":
        q = (
            db.query(StudentDB)
            .join(ParentStudentDB, ParentStudentDB.student_id == StudentDB.id)
            .filter(ParentStudentDB.parent_user_id == user.id)
            .order_by(StudentDB.grade.asc(), StudentDB.section.asc(), StudentDB.name.asc())
        )
        payload["students"] = [
            {
                "id": str(s.id),
                "name": s.name,
                "admission_no": s.admission_no,
                "grade": s.grade,
                "section": s.section,
            }
            for s in q.all()
        ]

    # Teacher → assigned grade/section(s) & subjects
    if role_lower in ["teacher", "classteacher", "subjectteacher"]:
        rows = (
            db.query(TeacherAssignmentDB)
            .filter(TeacherAssignmentDB.teacher_user_id == user.id)
            .order_by(TeacherAssignmentDB.grade.asc(), TeacherAssignmentDB.section.asc())
            .all()
        )
        subj_ids = [r.subject_id for r in rows if r.subject_id]
        subjects_by_id = {s.id: s.name for s in db.query(Subject).filter(Subject.id.in_(subj_ids)).all()} if subj_ids else {}
        assignments = []
        for r in rows:
            assignments.append({
                "id": str(r.id),
                "grade": r.grade,
                "section": r.section,
                "role_type": r.role_type,
                "subject_id": str(r.subject_id) if r.subject_id else None,
                "subject_name": subjects_by_id.get(r.subject_id) if r.subject_id else None,
            })
        payload["assignments"] = assignments
        payload["is_class_teacher"] = any(a["role_type"] == "ClassTeacher" for a in assignments)
        payload["primary_class"] = {
            "grade": assignments[0]["grade"],
            "section": assignments[0]["section"]
        } if assignments else None

    # Student → mapped student record
    if role_lower == "student":
        st = None
        if user.school_id:
            # Match by admission number prefix or email or student_id in permissions/notes
            prefix = user.email.split("@")[0]
            st = db.query(StudentDB).filter(
                StudentDB.school_id == user.school_id,
                (StudentDB.admission_no.ilike(prefix) | StudentDB.name.ilike(user.full_name or ""))
            ).first()
        if st:
            payload["student_id"] = str(st.id)
            payload["student_name"] = st.name
            payload["grade"] = st.grade
            payload["section"] = st.section
            payload["roll_no"] = st.roll_no
            payload["admission_no"] = st.admission_no
            payload["photo_url"] = st.photo_url

    return payload


@router.post("/login")
def login(payload: LoginRequest):
    db = SessionLocal()
    try:
        email_clean = (payload.email or "").strip().lower()
        if not email_clean or not payload.password:
            raise HTTPException(status_code=401, detail="Invalid email or password")

        user = db.query(UserDB).filter(func.lower(UserDB.email) == email_clean).first()

        # If user not found by email, check if email matches a school official email or school code
        if not user:
            school_match = db.query(SchoolDB).filter(
                (func.lower(SchoolDB.email) == email_clean) |
                (func.upper(SchoolDB.code) == (payload.email or "").strip().upper())
            ).first()
            if school_match and (not payload.school_id or str(school_match.id) == str(payload.school_id)):
                user = db.query(UserDB).filter(
                    UserDB.school_id == school_match.id,
                    UserDB.role.ilike("admin"),
                ).first()

        if not user or not verify_password(payload.password, user.password_hash):
            raise HTTPException(status_code=401, detail="Invalid email or password")

        if (
            payload.school_id
            and (user.role or "").strip().lower() != "superadmin"
            and str(user.school_id or "") != str(payload.school_id)
        ):
            raise HTTPException(status_code=403, detail="This account belongs to a different school. Please clear or change the selected school.")

        if getattr(user, "deleted_at", None) is not None or not user.is_active:
            raise HTTPException(status_code=403, detail="Your account has been deactivated. Please contact your school administrator.")

        school = db.query(SchoolDB).filter(SchoolDB.id == user.school_id).first() if user.school_id else None
        if school and getattr(school, "is_suspended", False) and (user.role or "").strip().lower() != "superadmin":
            raise HTTPException(status_code=403, detail="Your school account has been suspended. Please contact support.")

        token = create_access_token({
            "sub": str(user.id),
            "role": user.role,
            "school_id": str(user.school_id) if user.school_id else None,
            "pwd_v": compute_password_version(user.password_hash),
        })

        user_payload = build_user_payload(db, user, school)

        return {
            "access_token": token,
            "token_type": "bearer",
            "user": user_payload,
            "must_reset_password": getattr(user, "must_reset_password", False),
        }
    finally:
        db.close()


class ForceChangePasswordRequest(BaseModel):
    new_password: str


@router.post("/force-change-password")
def force_change_password(payload: ForceChangePasswordRequest, user: UserDB = Depends(get_current_user)):
    """Force password change on first login. Clears the must_reset_password flag and issues a fresh token."""
    if len(payload.new_password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")

    db = SessionLocal()
    try:
        db_user = db.query(UserDB).filter(UserDB.id == user.id).first()
        if not db_user:
            raise HTTPException(status_code=404, detail="User not found.")

        db_user.password_hash = hash_password(payload.new_password)
        db_user.must_reset_password = False
        db_user.updated_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(db_user)

        school = db.query(SchoolDB).filter(SchoolDB.id == db_user.school_id).first() if db_user.school_id else None
        new_token = create_access_token({
            "sub": str(db_user.id),
            "role": db_user.role,
            "school_id": str(db_user.school_id) if db_user.school_id else None,
            "pwd_v": compute_password_version(db_user.password_hash),
        })

        return {
            "success": True,
            "message": "Password updated successfully. Welcome aboard!",
            "access_token": new_token,
            "user": build_user_payload(db, db_user, school),
        }
    finally:
        db.close()


@router.post("/register-parent")
def register_parent(payload: ParentRegisterRequest):
    """Parent self-registration with school selection."""
    email_clean = validate_email(payload.email, field_name="Parent Email")
    name_clean = validate_full_name(payload.full_name, field_name="Parent Full Name")
    phone_clean = validate_phone(payload.phone, required=False, field_name="Parent Mobile Number") if payload.phone else None

    db = SessionLocal()
    try:
        existing = db.query(UserDB).filter(UserDB.email == email_clean).first()
        if existing:
            raise HTTPException(status_code=400, detail="User with this email already exists")

        school = db.query(SchoolDB).filter(SchoolDB.id == payload.school_id).first()
        if not school:
            raise HTTPException(status_code=404, detail="Selected school not found")

        new_user = UserDB(
            school_id=school.id,
            email=email_clean,
            password_hash=hash_password(payload.password),
            full_name=name_clean,
            phone=phone_clean,
            role="Parent",
            email_verified=True,
        )
        db.add(new_user)
        db.commit()
        db.refresh(new_user)

        token = create_access_token({
            "sub": str(new_user.id),
            "role": new_user.role,
            "school_id": str(new_user.school_id),
            "pwd_v": compute_password_version(new_user.password_hash),
        })

        return {
            "access_token": token,
            "token_type": "bearer",
            "user": build_user_payload(db, new_user, school),
        }
    finally:
        db.close()


@router.get("/me")
def me(user: UserDB = Depends(get_current_user)):
    db = SessionLocal()
    try:
        return build_user_payload(db, user)
    finally:
        db.close()


class ForgotPasswordRequest(BaseModel):
    email: str
    school_id: Optional[str] = None


class VerifyRecoveryCodeRequest(BaseModel):
    email: str
    recovery_code: str
    school_id: Optional[str] = None


class ResetPasswordRequest(BaseModel):
    email: str
    reset_authorization: str
    new_password: str
    school_id: Optional[str] = None


def _hash_recovery_secret(purpose: str, user_id: str, school_id: str, secret_value: str) -> str:
    """Compute a keyed HMAC-SHA256 digest bound to purpose, user account, and school context."""
    msg = f"{purpose}:{user_id}:{school_id or ''}:{secret_value.strip()}".encode("utf-8")
    return hmac.new(settings.JWT_SECRET_KEY.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _resolve_recovery_user(db, email_raw: str, school_id: Optional[str] = None) -> Optional[UserDB]:
    email_clean = (email_raw or "").strip().lower()
    if not email_clean:
        return None
    q = db.query(UserDB).filter(func.lower(UserDB.email) == email_clean)
    if school_id:
        q = q.filter(UserDB.school_id == school_id)
    user = q.first()
    if not user:
        school_q = db.query(SchoolDB).filter(
            (func.lower(SchoolDB.email) == email_clean) |
            (func.upper(SchoolDB.code) == (email_raw or "").strip().upper())
        )
        if school_id:
            school_q = school_q.filter(SchoolDB.id == school_id)
        school_match = school_q.first()
        if school_match:
            user = db.query(UserDB).filter(
                UserDB.school_id == school_match.id,
                UserDB.role.ilike("admin"),
            ).first()
    if not user or not user.is_active or getattr(user, "deleted_at", None) is not None:
        return None
    return user


@router.post("/forgot-password")
def forgot_password(payload: ForgotPasswordRequest):
    """
    Generate a single-use, 5-minute recovery code, store only its keyed hash in DB,
    and deliver it strictly to the user's registered email address.
    Never returns the recovery code in the API response and prevents account enumeration.
    """
    generic_response = {
        "success": True,
        "message": "If this email is registered, a recovery code has been sent to your registered email address.",
    }
    db = SessionLocal()
    try:
        user = _resolve_recovery_user(db, payload.email, payload.school_id)
        if not user:
            return generic_response

        # Cryptographically secure 6-digit recovery code
        recovery_code = f"{secrets.randbelow(900000) + 100000}"
        school_ctx = str(user.school_id) if user.school_id else ""
        code_digest = _hash_recovery_secret("PASSWORD_RESET", str(user.id), school_ctx, recovery_code)

        # Invalidate any prior unused recovery codes and reset authorizations for this user
        db.query(OtpTokenDB).filter(
            OtpTokenDB.token_type.in_(["PASSWORD_RESET", "PASSWORD_RESET_AUTH"]),
            OtpTokenDB.identifier == str(user.id),
            OtpTokenDB.is_used == False,
        ).update({"is_used": True}, synchronize_session=False)
        db.commit()

        expire_secs = getattr(settings, "PASSWORD_RESET_EXPIRE_SECONDS", 300)
        entry = OtpTokenDB(
            token_type="PASSWORD_RESET",
            identifier=str(user.id),
            token=code_digest,
            short_code=None,
            school_id=user.school_id,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=expire_secs),
            is_used=False,
            attempts=0,
        )
        entry.payload = {
            "user_id": str(user.id),
            "school_id": school_ctx or None,
            "purpose": "PASSWORD_RESET",
        }
        db.add(entry)
        db.commit()

        # Deliver recovery code strictly via email (never in-app, SMS, WhatsApp, or API response)
        try:
            from services.notification_service import send_email
            expire_mins = max(1, expire_secs // 60)
            html_body = f"""
            <div style="font-family: 'Segoe UI', Arial, sans-serif; max-width: 540px; margin: auto; padding: 28px; border: 1px solid #e2e8f0; border-radius: 12px; background: #ffffff;">
                <h2 style="color: #0f172a; margin-top: 0;">Password Recovery Code</h2>
                <p style="font-size: 14px; color: #334155; line-height: 1.6;">
                    We received a request to reset your password. Use the verification code below to continue:
                </p>
                <div style="background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 8px; padding: 16px; text-align: center; margin: 20px 0;">
                    <span style="font-size: 28px; font-weight: 800; letter-spacing: 6px; color: #1e293b;">{recovery_code}</span>
                </div>
                <p style="font-size: 13px; color: #64748b; line-height: 1.5;">
                    This code expires in <strong>{expire_mins} minutes</strong> and can only be used once. If you did not request a password reset, you can safely ignore this email.
                </p>
            </div>
            """
            ok = send_email(
                to_email=user.email,
                subject="Your Password Recovery Code",
                html_content=html_body,
            )
            if not ok:
                logger.warning("Password recovery email dispatch returned False.")
        except Exception as e:
            logger.warning(f"Password recovery email dispatch error: {type(e).__name__}")

        return generic_response
    finally:
        db.close()


@router.post("/verify-recovery-code")
def verify_recovery_code(payload: VerifyRecoveryCodeRequest):
    """
    Verify the email recovery code server-side and issue a short-lived,
    single-use reset_authorization token for password reset.
    """
    invalid_msg = "Invalid or expired recovery code. Please request a new one."
    db = SessionLocal()
    try:
        user = _resolve_recovery_user(db, payload.email, payload.school_id)
        if not user:
            raise HTTPException(status_code=400, detail=invalid_msg)

        db_token = (
            db.query(OtpTokenDB)
            .filter(
                OtpTokenDB.token_type == "PASSWORD_RESET",
                OtpTokenDB.identifier == str(user.id),
                OtpTokenDB.is_used == False,
            )
            .order_by(OtpTokenDB.created_at.desc())
            .first()
        )
        if not db_token or is_datetime_expired(db_token.expires_at):
            raise HTTPException(status_code=400, detail=invalid_msg)

        # Enforce school binding
        school_ctx = str(user.school_id) if user.school_id else ""
        token_school_ctx = str(db_token.school_id) if db_token.school_id else ""
        if token_school_ctx != school_ctx:
            raise HTTPException(status_code=400, detail=invalid_msg)

        max_attempts = getattr(settings, "PASSWORD_RESET_MAX_ATTEMPTS", 5)
        if (db_token.attempts or 0) >= max_attempts:
            db_token.is_used = True
            db.commit()
            raise HTTPException(status_code=429, detail="Too many failed verification attempts. Please request a new recovery code.")

        expected_digest = _hash_recovery_secret("PASSWORD_RESET", str(user.id), school_ctx, payload.recovery_code or "")
        if not hmac.compare_digest(db_token.token, expected_digest):
            db_token.attempts = (db_token.attempts or 0) + 1
            if db_token.attempts >= max_attempts:
                db_token.is_used = True
            db.commit()
            if db_token.attempts >= max_attempts:
                raise HTTPException(status_code=429, detail="Too many failed verification attempts. Please request a new recovery code.")
            raise HTTPException(status_code=400, detail=invalid_msg)

        # Mark recovery code single-use
        db_token.is_used = True

        # Invalidate any prior unused reset authorizations for this user
        db.query(OtpTokenDB).filter(
            OtpTokenDB.token_type == "PASSWORD_RESET_AUTH",
            OtpTokenDB.identifier == str(user.id),
            OtpTokenDB.is_used == False,
        ).update({"is_used": True}, synchronize_session=False)

        # Issue short-lived, single-use reset authorization
        reset_auth = secrets.token_urlsafe(32)
        auth_digest = _hash_recovery_secret("PASSWORD_RESET_AUTH", str(user.id), school_ctx, reset_auth)
        expire_secs = getattr(settings, "PASSWORD_RESET_EXPIRE_SECONDS", 300)

        auth_entry = OtpTokenDB(
            token_type="PASSWORD_RESET_AUTH",
            identifier=str(user.id),
            token=auth_digest,
            short_code=None,
            school_id=user.school_id,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=expire_secs),
            is_used=False,
            attempts=0,
        )
        auth_entry.payload = {
            "user_id": str(user.id),
            "school_id": school_ctx or None,
            "purpose": "PASSWORD_RESET_AUTH",
        }
        db.add(auth_entry)
        db.commit()

        return {
            "success": True,
            "message": "Recovery code verified. Please set your new password.",
            "reset_authorization": reset_auth,
            "expires_in_seconds": expire_secs,
        }
    finally:
        db.close()


@router.post("/reset-password")
def reset_password(payload: ResetPasswordRequest):
    """Reset password using a verified, single-use reset_authorization token."""
    invalid_msg = "Invalid or expired reset authorization. Please verify your recovery code again."
    if not payload.new_password or len(payload.new_password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters.")

    db = SessionLocal()
    try:
        user = _resolve_recovery_user(db, payload.email, payload.school_id)
        if not user:
            raise HTTPException(status_code=400, detail=invalid_msg)

        auth_token = (
            db.query(OtpTokenDB)
            .filter(
                OtpTokenDB.token_type == "PASSWORD_RESET_AUTH",
                OtpTokenDB.identifier == str(user.id),
                OtpTokenDB.is_used == False,
            )
            .order_by(OtpTokenDB.created_at.desc())
            .first()
        )
        if not auth_token or is_datetime_expired(auth_token.expires_at):
            raise HTTPException(status_code=400, detail=invalid_msg)

        school_ctx = str(user.school_id) if user.school_id else ""
        token_school_ctx = str(auth_token.school_id) if auth_token.school_id else ""
        if token_school_ctx != school_ctx:
            raise HTTPException(status_code=400, detail=invalid_msg)

        expected_auth_digest = _hash_recovery_secret("PASSWORD_RESET_AUTH", str(user.id), school_ctx, payload.reset_authorization or "")
        if not hmac.compare_digest(auth_token.token, expected_auth_digest):
            raise HTTPException(status_code=400, detail=invalid_msg)

        # Invalidate all recovery codes and reset authorizations for this user
        db.query(OtpTokenDB).filter(
            OtpTokenDB.token_type.in_(["PASSWORD_RESET", "PASSWORD_RESET_AUTH"]),
            OtpTokenDB.identifier == str(user.id),
            OtpTokenDB.is_used == False,
        ).update({"is_used": True}, synchronize_session=False)

        # Update password (changing password_hash automatically revokes all existing JWTs via pwd_v)
        user.password_hash = hash_password(payload.new_password)
        user.must_reset_password = False
        user.updated_at = datetime.now(timezone.utc)
        db.commit()

        return {
            "success": True,
            "message": "Password has been reset successfully. Please sign in with your new password.",
        }
    finally:
        db.close()


# ── Parent Mobile OTP Authentication Store & Endpoints ─────
_parent_otps: Dict[str, dict] = {}


@router.post("/parent/send-otp", summary="Send 6-digit login OTP to verified parent phone")
def parent_send_otp(payload: ParentSendOtpRequest):
    """
    Zero-Registration Parent Flow:
    1. Validates phone against StudentDB strictly within the selected school.
    2. Generates 6-digit OTP code with 5-minute expiry.
    3. Dispatches OTP via WhatsApp/SMS (with simulated fallback for dev).
    """
    clean_phone = validate_phone(payload.phone, required=True, field_name="Parent Mobile Number")

    db = SessionLocal()
    try:
        school = db.query(SchoolDB).filter(SchoolDB.id == payload.school_id, SchoolDB.is_active == True).first()
        if not school:
            raise HTTPException(status_code=404, detail="Selected school institution not found.")

        # Search students strictly scoped to this school
        students = db.query(StudentDB).filter(
            StudentDB.school_id == school.id,
            StudentDB.is_active == True,
            (
                StudentDB.father_phone.ilike(f"%{clean_phone}%") |
                StudentDB.mother_phone.ilike(f"%{clean_phone}%") |
                StudentDB.emergency_contact_phone.ilike(f"%{clean_phone}%")
            )
        ).all()

        # Check if parent user already exists for this school
        existing_user = db.query(UserDB).filter(
            UserDB.school_id == school.id,
            UserDB.phone == clean_phone,
            UserDB.role == "Parent"
        ).first()

        if not students and not existing_user:
            raise HTTPException(
                status_code=404,
                detail=f"No student records found matching mobile number +91 {clean_phone} at {school.name}. Please verify your number or contact the school office."
            )

        cache_key = f"{school.id}:{clean_phone}"

        # If a pre-seeded active OTP token exists in DB, honor it; otherwise generate random 6-digit OTP
        existing_token = get_active_otp_token(db, "PARENT_OTP", cache_key)
        if existing_token and not is_datetime_expired(existing_token.expires_at) and existing_token.token:
            otp = existing_token.token
        else:
            otp = f"{100000 + secrets.randbelow(900000)}"
            save_otp_token(
                db=db,
                token_type="PARENT_OTP",
                identifier=cache_key,
                token=otp,
                school_id=school.id,
                expires_in_seconds=300,
                payload={"students": [str(s.id) for s in students]}
            )

        _parent_otps[cache_key] = {
            "otp": otp,
            "expires": datetime.now(timezone.utc) + timedelta(minutes=5),
            "attempts": 0,
            "students": [str(s.id) for s in students],
        }

        # Dispatch via DLT SMS Gateway (MetaReach / AGPK Academy template)
        sms_sent = False
        try:
            from services.sms_service import dispatch_login_otp
            sms_sent = dispatch_login_otp(to_phone=clean_phone, otp=otp)
        except Exception as sms_err:
            logger.error(f"SMS OTP dispatch exception: {sms_err}")

        # Also dispatch via WhatsApp if configured
        try:
            from services.notification_service import send_whatsapp_message
            send_whatsapp_message(
                to_phone=f"+91{clean_phone}",
                custom_text=f"Welcome to AGPK Academy login. Your verification code is {otp}. This OTP will expire in 5 minutes"
            )
        except Exception:
            pass

        is_dev = settings.DATABASE_URL.startswith("sqlite")
        if not sms_sent:
            if is_dev:
                logger.warning(f"[PARENT OTP][DEV] Mobile: +91******{clean_phone[-4:]} | OTP: {otp}")
            else:
                logger.warning(f"[PARENT OTP] SMS delivery failed for +91******{clean_phone[-4:]}")
            if not is_dev:
                raise HTTPException(
                    status_code=502 if settings.effective_sms_api_key else 503,
                    detail="Failed to deliver SMS verification code to your mobile number. Please verify number or try again shortly."
                    if settings.effective_sms_api_key
                    else "SMS verification service is not configured. Please contact support."
                )

        resp = {
            "success": True,
            "message": f"Verification OTP sent to +91 ******{clean_phone[-4:]}",
            "school_name": school.name,
            "students": [
                {
                    "id": str(s.id),
                    "name": s.name,
                    "grade": s.grade,
                    "section": s.section,
                    "admission_no": s.admission_no,
                    "roll_no": s.roll_no,
                }
                for s in students
            ],
        }
        if is_dev:
            resp["otp"] = otp
        return resp
    finally:
        db.close()


@router.post("/parent/verify-otp", summary="Verify OTP and check for primary confirmation")
def parent_verify_otp(payload: ParentVerifyOtpRequest):
    """
    Verifies real OTP sent to parent mobile:
    - If user already confirmed as primary: returns JWT immediately.
    - If first time: returns status NEED_PRIMARY_CONFIRMATION for student confirmation dialog.
    """
    clean_phone = validate_phone(payload.phone, required=True, field_name="Parent Mobile Number")

    db = SessionLocal()
    try:
        cache_key = f"{payload.school_id}:{clean_phone}"
        db_token = get_active_otp_token(db, "PARENT_OTP", cache_key)
        otp_entry = _parent_otps.get(cache_key)

        if not db_token and not otp_entry:
            raise HTTPException(status_code=400, detail="No active verification code found for this mobile number. Please request a new OTP.")

        if db_token:
            if is_datetime_expired(db_token.expires_at):
                db_token.is_used = True
                db.commit()
                if cache_key in _parent_otps:
                    del _parent_otps[cache_key]
                raise HTTPException(status_code=400, detail="OTP has expired. Please request a new code.")
            db_token.attempts += 1
            if db_token.attempts > 5:
                db_token.is_used = True
                db.commit()
                if cache_key in _parent_otps:
                    del _parent_otps[cache_key]
                raise HTTPException(status_code=429, detail="Too many invalid attempts. Please request a new code.")
            if db_token.token != payload.otp.strip():
                db.commit()
                raise HTTPException(status_code=400, detail="Incorrect verification code. Please check and try again.")
            db_token.is_used = True
            db.commit()
            if cache_key in _parent_otps:
                del _parent_otps[cache_key]
        else:
            if otp_entry["expires"] < datetime.now(timezone.utc):
                del _parent_otps[cache_key]
                raise HTTPException(status_code=400, detail="OTP has expired. Please request a new code.")
            otp_entry["attempts"] += 1
            if otp_entry["attempts"] > 5:
                del _parent_otps[cache_key]
                raise HTTPException(status_code=429, detail="Too many invalid attempts. Please request a new code.")
            if otp_entry["otp"] != payload.otp.strip():
                raise HTTPException(status_code=400, detail="Incorrect verification code. Please check and try again.")
            del _parent_otps[cache_key]

        school = db.query(SchoolDB).filter(SchoolDB.id == payload.school_id).first()

        # Check existing user
        user = db.query(UserDB).filter(
            UserDB.school_id == payload.school_id,
            UserDB.phone == clean_phone,
            UserDB.role == "Parent"
        ).first()
        if user and (not getattr(user, "is_active", True) or getattr(user, "deleted_at", None) is not None):
            raise HTTPException(status_code=403, detail="Account is inactive or deactivated.")
        if school and getattr(school, "is_suspended", False):
            raise HTTPException(status_code=403, detail="School account is currently suspended.")

        # Check if already linked with approved students
        has_links = False
        if user:
            links = db.query(ParentStudentDB).filter(
                ParentStudentDB.parent_user_id == user.id,
                ParentStudentDB.is_verified == True,
                ParentStudentDB.status == "approved",
            ).count()
            if links > 0:
                has_links = True

        # If user exists and verified, issue JWT directly
        if user and has_links:
            # Clean up OTP
            if cache_key in _parent_otps:
                del _parent_otps[cache_key]

            token = create_access_token({
                "sub": str(user.id),
                "role": user.role,
                "school_id": str(user.school_id),
                "pwd_v": compute_password_version(user.password_hash),
            })
            return {
                "status": "AUTHENTICATED",
                "access_token": token,
                "token_type": "bearer",
                "user": build_user_payload(db, user, school),
            }

        # First-time user needs primary mobile confirmation (if matched by StudentDB phone)
        students = db.query(StudentDB).filter(
            StudentDB.school_id == payload.school_id,
            StudentDB.is_active == True,
            (
                StudentDB.father_phone.ilike(f"%{clean_phone}%") |
                StudentDB.mother_phone.ilike(f"%{clean_phone}%") |
                StudentDB.emergency_contact_phone.ilike(f"%{clean_phone}%")
            )
        ).all()

        # If user exists from onboarding access request and has no approved links / no StudentDB phone match,
        # return restricted PENDING_APPROVAL session so they see their Pending/Rejected status screen.
        if user and not students:
            token = create_access_token({
                "sub": str(user.id),
                "role": user.role,
                "school_id": str(user.school_id),
                "pwd_v": compute_password_version(user.password_hash),
            })
            return {
                "status": "PENDING_APPROVAL",
                "access_token": token,
                "token_type": "bearer",
                "user": build_user_payload(db, user, school),
            }

        confirm_jti = secrets.token_urlsafe(24)
        save_otp_token(
            db,
            "PARENT_PRIMARY_CONFIRMED",
            f"{payload.school_id}:{clean_phone}",
            confirm_jti,
            expires_in_seconds=600,
            school_id=payload.school_id,
        )
        confirmation_token = create_access_token(
            {
                "purpose": "parent_primary_confirm",
                "school_id": str(payload.school_id),
                "phone": clean_phone,
                "jti": confirm_jti,
            },
            expires_minutes=10,
        )

        return {
            "status": "NEED_PRIMARY_CONFIRMATION",
            "confirmation_token": confirmation_token,
            "phone": clean_phone,
            "school_id": payload.school_id,
            "school_name": school.name if school else "School",
            "students": [
                {
                    "id": str(s.id),
                    "name": s.name,
                    "grade": s.grade,
                    "section": s.section,
                    "admission_no": s.admission_no,
                    "roll_no": s.roll_no,
                }
                for s in students
            ]
        }
    finally:
        db.close()


@router.post("/parent/confirm-primary", summary="Confirm mobile as primary contact and complete login")
def parent_confirm_primary(payload: ParentConfirmPrimaryRequest):
    """
    Confirms the phone as the primary registered contact:
    1. Creates parent UserDB if not exists.
    2. Links all matching scholars in ParentStudentDB as verified primary contact.
    3. Issues JWT access token.
    """
    clean_phone = validate_phone(payload.phone, required=True, field_name="Parent Mobile Number")
    db = SessionLocal()
    try:
        school = db.query(SchoolDB).filter(SchoolDB.id == payload.school_id).first()
        if not school:
            raise HTTPException(status_code=404, detail="School not found")

        cache_key = f"{school.id}:{clean_phone}"
        verified_via_token = False

        if payload.confirmation_token:
            from jose import jwt as jose_jwt, JWTError
            try:
                claims = jose_jwt.decode(
                    payload.confirmation_token,
                    settings.JWT_SECRET_KEY,
                    algorithms=[settings.JWT_ALGORITHM],
                )
            except JWTError:
                raise HTTPException(status_code=401, detail="Invalid or expired confirmation session. Please verify OTP again.")
            if (
                claims.get("purpose") != "parent_primary_confirm"
                or str(claims.get("school_id")) != str(school.id)
                or claims.get("phone") != clean_phone
                or not claims.get("jti")
            ):
                raise HTTPException(status_code=401, detail="Invalid confirmation token for this mobile number.")

            confirm_entry = get_active_otp_token(db, "PARENT_PRIMARY_CONFIRMED", cache_key)
            if not confirm_entry or is_datetime_expired(confirm_entry.expires_at) or confirm_entry.token != claims.get("jti"):
                raise HTTPException(status_code=401, detail="Confirmation session expired or already used. Please verify OTP again.")
            confirm_entry.is_used = True
            db.commit()
            verified_via_token = True

        if not verified_via_token:
            if not payload.otp or not payload.otp.strip():
                raise HTTPException(status_code=401, detail="OTP verification is required before confirming primary contact.")
            db_token = get_active_otp_token(db, "PARENT_OTP", cache_key)
            otp_entry = _parent_otps.get(cache_key)
            if not db_token and not otp_entry:
                raise HTTPException(status_code=400, detail="No active verification code found. Please request a new OTP.")
            if db_token:
                if is_datetime_expired(db_token.expires_at):
                    db_token.is_used = True
                    db.commit()
                    raise HTTPException(status_code=400, detail="OTP has expired. Please request a new code.")
                db_token.attempts += 1
                if db_token.attempts > 5:
                    db_token.is_used = True
                    db.commit()
                    raise HTTPException(status_code=429, detail="Too many invalid attempts. Please request a new code.")
                if db_token.token != payload.otp.strip():
                    db.commit()
                    raise HTTPException(status_code=400, detail="Incorrect verification code.")
                db_token.is_used = True
                db.commit()
            else:
                if otp_entry["expires"] < datetime.now(timezone.utc):
                    del _parent_otps[cache_key]
                    raise HTTPException(status_code=400, detail="OTP has expired. Please request a new code.")
                otp_entry["attempts"] += 1
                if otp_entry["attempts"] > 5:
                    del _parent_otps[cache_key]
                    raise HTTPException(status_code=429, detail="Too many invalid attempts. Please request a new code.")
                if otp_entry["otp"] != payload.otp.strip():
                    raise HTTPException(status_code=400, detail="Incorrect verification code.")

        # Find or create User
        user = db.query(UserDB).filter(
            UserDB.school_id == school.id,
            UserDB.phone == clean_phone,
            UserDB.role == "Parent"
        ).first()

        # Query matching students
        query = db.query(StudentDB).filter(
            StudentDB.school_id == school.id,
            StudentDB.is_active == True,
            (
                StudentDB.father_phone.ilike(f"%{clean_phone}%") |
                StudentDB.mother_phone.ilike(f"%{clean_phone}%") |
                StudentDB.emergency_contact_phone.ilike(f"%{clean_phone}%")
            )
        )
        if payload.student_ids:
            query = query.filter(StudentDB.id.in_(payload.student_ids))
        students = query.all()

        if not user:
            # Build representative name from students
            primary_name = f"Parent of {students[0].name}" if students else "Parent"
            if students and students[0].father_name and students[0].father_phone and clean_phone in students[0].father_phone:
                primary_name = students[0].father_name
            elif students and students[0].mother_name and students[0].mother_phone and clean_phone in students[0].mother_phone:
                primary_name = students[0].mother_name

            user = UserDB(
                school_id=school.id,
                email=f"{clean_phone}@{school.code or 'sch'}.technula.local".lower(),
                phone=clean_phone,
                full_name=primary_name,
                password_hash=hash_password(secrets.token_urlsafe(16)),
                role="Parent",
                email_verified=True,
            )
            db.add(user)
            db.commit()
            db.refresh(user)

        # Link students to parent
        for s in students:
            link = db.query(ParentStudentDB).filter(
                ParentStudentDB.parent_user_id == user.id,
                ParentStudentDB.student_id == s.id
            ).first()
            if not link:
                relation = "Father" if (s.father_phone and clean_phone in s.father_phone) else \
                           "Mother" if (s.mother_phone and clean_phone in s.mother_phone) else "Guardian"
                link = ParentStudentDB(
                    parent_user_id=user.id,
                    student_id=s.id,
                    relation=relation,
                    is_primary=True,
                    is_verified=True,
                )
                db.add(link)
            else:
                link.is_primary = True
                link.is_verified = True

        db.commit()

        # Clean up OTP entry
        cache_key = f"{school.id}:{clean_phone}"
        if cache_key in _parent_otps:
            del _parent_otps[cache_key]

        token = create_access_token({
            "sub": str(user.id),
            "role": user.role,
            "school_id": str(user.school_id),
            "pwd_v": compute_password_version(user.password_hash),
        })

        return {
            "status": "AUTHENTICATED",
            "access_token": token,
            "token_type": "bearer",
            "user": build_user_payload(db, user, school),
        }
    finally:
        db.close()


# ── Separate Parent Onboarding Workflow (Link Code & Access Request) ─────────

class OnboardingSendOtpRequest(BaseModel):
    school_id: str
    phone: str
    mode: Optional[str] = "link_code"  # link_code | access_request


class OnboardingLinkCodeRequest(BaseModel):
    school_id: str
    phone: str
    otp: str
    parent_name: str
    admission_no: str
    relation: Optional[str] = "Guardian"
    link_code: str


class OnboardingAccessRequestPayload(BaseModel):
    school_id: str
    phone: str
    otp: str
    parent_name: str
    admission_no: str
    relation: Optional[str] = "Guardian"
    reason: str


def _verify_onboarding_otp_token(db: Session, school_id: str, clean_phone: str, otp_code: str) -> None:
    cache_key = f"{school_id}:{clean_phone}"
    db_token = get_active_otp_token(db, "PARENT_ONBOARDING_OTP", cache_key)
    if not db_token:
        raise HTTPException(status_code=400, detail="No active onboarding OTP found. Please request a new verification code.")
    if is_datetime_expired(db_token.expires_at):
        db_token.is_used = True
        db.commit()
        raise HTTPException(status_code=400, detail="Verification OTP has expired. Please request a new code.")
    db_token.attempts += 1
    if db_token.attempts > 5:
        db_token.is_used = True
        db.commit()
        raise HTTPException(status_code=429, detail="Too many invalid OTP attempts. Please request a new verification code.")
    if db_token.token != (otp_code or "").strip():
        db.commit()
        raise HTTPException(status_code=400, detail="Incorrect verification OTP. Please check and try again.")
    db_token.is_used = True
    db.commit()


def _get_or_create_parent_account(db: Session, school: SchoolDB, clean_phone: str, parent_name: str) -> UserDB:
    user = db.query(UserDB).filter(
        UserDB.school_id == school.id,
        UserDB.phone == clean_phone,
        UserDB.role == "Parent",
    ).first()
    if user:
        if parent_name and (not user.full_name or user.full_name.startswith("Parent (")):
            user.full_name = parent_name
        return user

    pseudo_email = f"{clean_phone}@parent.{school.code.lower()}.eduflow.in"
    existing_email = db.query(UserDB).filter(UserDB.email == pseudo_email).first()
    if existing_email:
        pseudo_email = f"{clean_phone}.{uuid.uuid4().hex[:4]}@parent.{school.code.lower()}.eduflow.in"

    user = UserDB(
        school_id=school.id,
        full_name=parent_name,
        email=pseudo_email,
        phone=clean_phone,
        password_hash=hash_password(secrets.token_urlsafe(16)),
        role="Parent",
        is_active=True,
    )
    db.add(user)
    db.flush()
    return user


@router.post("/parent/onboarding/send-otp", summary="Send onboarding OTP for unregistered parent verification")
def parent_onboarding_send_otp(payload: OnboardingSendOtpRequest):
    """
    Separate OTP workflow for unregistered parents linking via Parent Link Code or requesting access.
    Does NOT expose any student information.
    """
    clean_phone = validate_phone(payload.phone, required=True, field_name="Mobile Number")
    db = SessionLocal()
    try:
        school = db.query(SchoolDB).filter(SchoolDB.id == payload.school_id, SchoolDB.is_active == True).first()
        if not school:
            raise HTTPException(status_code=404, detail="Selected school institution not found.")

        cache_key = f"{school.id}:{clean_phone}"
        existing_token = get_active_otp_token(db, "PARENT_ONBOARDING_OTP", cache_key)
        if existing_token and not is_datetime_expired(existing_token.expires_at) and existing_token.token:
            otp = existing_token.token
        else:
            otp = f"{100000 + secrets.randbelow(900000)}"
            save_otp_token(
                db=db,
                token_type="PARENT_ONBOARDING_OTP",
                identifier=cache_key,
                token=otp,
                school_id=school.id,
                expires_in_seconds=300,
                payload={"mode": payload.mode or "link_code"},
            )

        sms_sent = False
        try:
            from services.sms_service import dispatch_login_otp
            sms_sent = dispatch_login_otp(to_phone=clean_phone, otp=otp)
        except Exception as sms_err:
            logger.error(f"Onboarding SMS OTP dispatch exception: {sms_err}")

        is_dev = settings.DATABASE_URL.startswith("sqlite")
        if not sms_sent:
            if is_dev:
                logger.warning(f"[PARENT ONBOARDING OTP][DEV] Mobile: +91******{clean_phone[-4:]} | OTP: {otp}")
            else:
                logger.warning(f"[PARENT ONBOARDING OTP] SMS delivery failed for +91******{clean_phone[-4:]}")
            if not is_dev:
                raise HTTPException(
                    status_code=502 if settings.effective_sms_api_key else 503,
                    detail="Failed to deliver SMS verification code."
                    if settings.effective_sms_api_key
                    else "SMS verification service is not configured. Please contact support."
                )

        resp = {
            "success": True,
            "message": f"Verification OTP sent to +91 ******{clean_phone[-4:]}",
            "school_name": school.name,
        }
        if is_dev:
            resp["otp"] = otp
        return resp
    finally:
        db.close()


@router.post("/parent/onboarding/link-code", summary="Verify OTP + Parent Link Code and link student")
def parent_onboarding_link_code(payload: OnboardingLinkCodeRequest):
    """
    Verifies mobile OTP ownership and validates Parent Link Code against the selected school
    and specific student admission_no. Enforces expiration, revocation, and usage restrictions.
    Never removes or replaces existing authorized guardians.
    """
    from models.parent_link_code_db import ParentLinkCodeDB
    from sqlalchemy import func

    clean_phone = validate_phone(payload.phone, required=True, field_name="Mobile Number")
    parent_name = validate_full_name(payload.parent_name, field_name="Parent Full Name")
    adm_no = (payload.admission_no or "").strip()
    clean_code = (payload.link_code or "").strip().upper()
    relation = (payload.relation or "Guardian").strip() or "Guardian"

    if not adm_no or not clean_code:
        raise HTTPException(status_code=400, detail="Admission number and Parent Link Code are required.")

    db = SessionLocal()
    try:
        school = db.query(SchoolDB).filter(SchoolDB.id == payload.school_id, SchoolDB.is_active == True).first()
        if not school:
            raise HTTPException(status_code=404, detail="Selected school institution not found.")

        _verify_onboarding_otp_token(db, str(school.id), clean_phone, payload.otp)

        student = db.query(StudentDB).filter(
            StudentDB.school_id == school.id,
            func.lower(StudentDB.admission_no) == adm_no.lower(),
            StudentDB.is_active == True,
        ).first()
        if not student:
            raise HTTPException(status_code=404, detail="Student not found in the selected school. Please check the admission number.")

        code_record = db.query(ParentLinkCodeDB).filter(
            ParentLinkCodeDB.school_id == school.id,
            ParentLinkCodeDB.student_id == student.id,
            ParentLinkCodeDB.code == clean_code,
        ).first()
        if not code_record:
            raise HTTPException(status_code=400, detail="Invalid Parent Link Code for this student and school.")
        if getattr(code_record, "is_revoked", False):
            raise HTTPException(status_code=400, detail="This Parent Link Code has been revoked by school administration.")
        if code_record.expires_at and is_datetime_expired(code_record.expires_at):
            raise HTTPException(status_code=400, detail="This Parent Link Code has expired. Please request a new code from the school.")
        max_uses = getattr(code_record, "max_uses", 1) or 1
        use_count = getattr(code_record, "use_count", 0) or 0
        if code_record.is_used or use_count >= max_uses:
            raise HTTPException(status_code=400, detail="This Parent Link Code has already been used.")

        user = _get_or_create_parent_account(db, school, clean_phone, parent_name)

        existing_link = db.query(ParentStudentDB).filter(
            ParentStudentDB.parent_user_id == user.id,
            ParentStudentDB.student_id == student.id,
        ).first()
        if existing_link and existing_link.is_verified and getattr(existing_link, "status", "approved") == "approved":
            raise HTTPException(status_code=409, detail="This student is already linked to your parent account.")

        if existing_link:
            existing_link.relation = relation
            existing_link.is_verified = True
            existing_link.status = "approved"
            existing_link.rejection_reason = None
        else:
            db.add(ParentStudentDB(
                parent_user_id=user.id,
                student_id=student.id,
                relation=relation,
                is_primary=False,
                is_verified=True,
                status="approved",
            ))

        code_record.use_count = use_count + 1
        if code_record.use_count >= max_uses:
            code_record.is_used = True
        code_record.used_by_user_id = user.id
        code_record.used_at = datetime.now(timezone.utc)

        db.commit()
        db.refresh(user)

        token = create_access_token({
            "sub": str(user.id),
            "role": user.role,
            "school_id": str(user.school_id),
            "pwd_v": compute_password_version(user.password_hash),
        })
        return {
            "status": "AUTHENTICATED",
            "access_token": token,
            "token_type": "bearer",
            "user": build_user_payload(db, user, school),
            "student": {
                "id": str(student.id),
                "name": student.name,
                "grade": student.grade,
                "section": student.section,
                "admission_no": student.admission_no,
            },
            "message": f"Successfully linked to {student.name}!",
        }
    finally:
        db.close()


@router.post("/parent/onboarding/request-access", summary="Submit parent access request after OTP verification")
def parent_onboarding_request_access(payload: OnboardingAccessRequestPayload):
    """
    Allows an unregistered parent without a link code to verify mobile OTP and submit
    an access request for admin review. Does NOT expose student PII before approval.
    """
    from sqlalchemy import func

    clean_phone = validate_phone(payload.phone, required=True, field_name="Mobile Number")
    parent_name = validate_full_name(payload.parent_name, field_name="Parent Full Name")
    adm_no = (payload.admission_no or "").strip()
    relation = (payload.relation or "Guardian").strip() or "Guardian"
    reason = (sanitize_text(payload.reason or "") or "").strip()[:350]
    if len(reason) < 3:
        raise HTTPException(status_code=400, detail="Reason for access must be at least 3 characters.")

    if not adm_no:
        raise HTTPException(status_code=400, detail="Student admission number is required.")

    db = SessionLocal()
    try:
        school = db.query(SchoolDB).filter(SchoolDB.id == payload.school_id, SchoolDB.is_active == True).first()
        if not school:
            raise HTTPException(status_code=404, detail="Selected school institution not found.")

        _verify_onboarding_otp_token(db, str(school.id), clean_phone, payload.otp)

        student = db.query(StudentDB).filter(
            StudentDB.school_id == school.id,
            func.lower(StudentDB.admission_no) == adm_no.lower(),
            StudentDB.is_active == True,
        ).first()
        if not student:
            raise HTTPException(status_code=404, detail="Unable to locate a matching active admission number at the selected school.")

        user = _get_or_create_parent_account(db, school, clean_phone, parent_name)

        existing_link = db.query(ParentStudentDB).filter(
            ParentStudentDB.parent_user_id == user.id,
            ParentStudentDB.student_id == student.id,
        ).first()
        if existing_link:
            cur_status = getattr(existing_link, "status", "approved" if existing_link.is_verified else "pending")
            if existing_link.is_verified and cur_status == "approved":
                raise HTTPException(status_code=409, detail="You already have approved access to this student. Please use Registered Parent Login.")
            if cur_status == "pending":
                raise HTTPException(status_code=409, detail="An access request for this student is already pending school approval.")
            # Allow re-request if previously rejected/revoked
            existing_link.status = "pending"
            existing_link.is_verified = False
            existing_link.relation = relation
            existing_link.request_reason = reason
            existing_link.rejection_reason = None
            link_obj = existing_link
        else:
            link_obj = ParentStudentDB(
                parent_user_id=user.id,
                student_id=student.id,
                relation=relation,
                is_primary=False,
                is_verified=False,
                status="pending",
                request_reason=reason,
            )
            db.add(link_obj)

        db.commit()
        db.refresh(user)

        # Notify school admins
        try:
            from services.notification_service import dispatch_multi_channel_notification
            admins = db.query(UserDB).filter(UserDB.school_id == school.id, UserDB.role == "Admin").all()
            for adm_user in admins:
                dispatch_multi_channel_notification(
                    db=db,
                    school_id=str(school.id),
                    user_id=str(adm_user.id),
                    title="New Parent Access Request",
                    message=f"{parent_name} (+91 {clean_phone}) requested {relation} access for Admission #{student.admission_no}.",
                    event_type="PARENT_ACCESS_REQUESTED",
                    payload={"link_id": str(link_obj.id)},
                )
        except Exception:
            pass

        token = create_access_token({
            "sub": str(user.id),
            "role": user.role,
            "school_id": str(user.school_id),
            "pwd_v": compute_password_version(user.password_hash),
        })
        return {
            "status": "PENDING_APPROVAL",
            "access_token": token,
            "token_type": "bearer",
            "user": build_user_payload(db, user, school),
            "request": {
                "link_id": str(link_obj.id),
                "admission_no": student.admission_no,
                "school_name": school.name,
                "status": "pending",
            },
            "message": "Your access request has been submitted for school administrator approval.",
        }
    finally:
        db.close()


@router.post("/superadmin/send-otp", summary="Send OTP for authorized SuperAdmin mobile")
def superadmin_send_otp(payload: SuperAdminSendOtpRequest):
    clean_phone = "".join(c for c in payload.phone if c.isdigit())[-10:]
    if clean_phone not in settings.authorized_superadmin_phones:
        raise HTTPException(
            status_code=403,
            detail="Unauthorized mobile number for SuperAdmin SaaS Platform access."
        )

    otp = str(secrets.randbelow(900000) + 100000)
    db_sa = SessionLocal()
    try:
        save_otp_token(
            db=db_sa,
            token_type="SUPERADMIN_OTP",
            identifier=clean_phone,
            token=otp,
            expires_in_seconds=300
        )
    finally:
        db_sa.close()

    _superadmin_otps[clean_phone] = {
        "otp": otp,
        "expires": datetime.now(timezone.utc) + timedelta(minutes=5),
        "attempts": 0,
    }

    # Dispatch via official DLT SMS Gateway (MetaReach / AGPK Academy)
    sms_sent = False
    try:
        from services.sms_service import dispatch_login_otp
        sms_sent = dispatch_login_otp(to_phone=clean_phone, otp=otp)
    except Exception as sms_err:
        logger.error(f"SuperAdmin SMS OTP dispatch error: {sms_err}")

    # Also dispatch via WhatsApp if configured
    try:
        from services.notification_service import send_whatsapp_message
        send_whatsapp_message(
            to_phone=f"+91{clean_phone}",
            custom_text=f"Welcome to AGPK Academy login. Your verification code is {otp}. This OTP will expire in 5 minutes"
        )
    except Exception:
        pass

    is_dev = settings.DATABASE_URL.startswith("sqlite")
    if not sms_sent:
        if is_dev:
            logger.warning(f"[SUPERADMIN OTP][DEV] Mobile: +91******{clean_phone[-4:]} | OTP: {otp}")
        else:
            logger.warning(f"[SUPERADMIN OTP] SMS delivery failed for +91******{clean_phone[-4:]}")
        if not is_dev:
            raise HTTPException(
                status_code=502 if settings.effective_sms_api_key else 503,
                detail="Failed to deliver SMS verification code to your mobile number. Please check SMS gateway credentials or try again."
                if settings.effective_sms_api_key
                else "SMS verification service is not configured."
            )

    resp = {
        "success": True,
        "message": f"Verification OTP sent to +91 ******{clean_phone[-4:]}",
    }
    if is_dev:
        resp["otp"] = otp
    return resp


@router.post("/superadmin/verify-otp", summary="Verify OTP and issue SuperAdmin JWT")
def superadmin_verify_otp(payload: SuperAdminVerifyOtpRequest):
    clean_phone = "".join(c for c in payload.phone if c.isdigit())[-10:]
    if clean_phone not in settings.authorized_superadmin_phones:
        raise HTTPException(status_code=403, detail="Unauthorized mobile number for SuperAdmin access.")

    db = SessionLocal()
    try:
        db_token = get_active_otp_token(db, "SUPERADMIN_OTP", clean_phone)
        otp_entry = _superadmin_otps.get(clean_phone)
        if not db_token and not otp_entry:
            raise HTTPException(status_code=400, detail="No active verification code found for this mobile number. Please request a new OTP.")

        if db_token:
            if is_datetime_expired(db_token.expires_at):
                db_token.is_used = True
                db.commit()
                if clean_phone in _superadmin_otps:
                    del _superadmin_otps[clean_phone]
                raise HTTPException(status_code=400, detail="OTP has expired. Please request a new code.")
            db_token.attempts += 1
            if db_token.attempts > 5:
                db_token.is_used = True
                db.commit()
                if clean_phone in _superadmin_otps:
                    del _superadmin_otps[clean_phone]
                raise HTTPException(status_code=429, detail="Too many invalid attempts. Please request a new code.")
            if db_token.token != payload.otp.strip():
                db.commit()
                raise HTTPException(status_code=400, detail="Incorrect verification code. Please check and try again.")
            db_token.is_used = True
            db.commit()
            if clean_phone in _superadmin_otps:
                del _superadmin_otps[clean_phone]
        else:
            if otp_entry["expires"] < datetime.now(timezone.utc):
                del _superadmin_otps[clean_phone]
                raise HTTPException(status_code=400, detail="OTP has expired. Please request a new code.")
            otp_entry["attempts"] += 1
            if otp_entry["attempts"] > 5:
                del _superadmin_otps[clean_phone]
                raise HTTPException(status_code=429, detail="Too many invalid attempts. Please request a new code.")
            if otp_entry["otp"] != payload.otp.strip():
                raise HTTPException(status_code=400, detail="Incorrect verification code. Please check and try again.")
            del _superadmin_otps[clean_phone]
        user = db.query(UserDB).filter(
            UserDB.role == "SuperAdmin",
            UserDB.phone.ilike(f"%{clean_phone}%")
        ).first()

        if not user:
            # Check if any SuperAdmin exists and attach phone
            super_user = db.query(UserDB).filter(UserDB.role == "SuperAdmin").first()
            if super_user and not super_user.phone:
                super_user.phone = f"+91{clean_phone}"
                db.commit()
                db.refresh(super_user)
                user = super_user
            else:
                user = UserDB(
                    email=f"superadmin.{clean_phone}@schoolos.com",
                    phone=f"+91{clean_phone}",
                    full_name=f"Platform Master SuperAdmin ({clean_phone[-4:]})",
                    role="SuperAdmin",
                    school_id=None,
                    password_hash=hash_password(secrets.token_urlsafe(16)),
                    is_active=True,
                    email_verified=True,
                )
                db.add(user)
                db.commit()
                db.refresh(user)

        token = create_access_token({
            "sub": str(user.id),
            "role": "SuperAdmin",
            "school_id": None,
            "pwd_v": compute_password_version(user.password_hash),
        })

        return {
            "status": "AUTHENTICATED",
            "access_token": token,
            "token_type": "bearer",
            "user": build_user_payload(db, user, None),
        }
    finally:
        db.close()



