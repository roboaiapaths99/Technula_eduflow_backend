"""
Fee Management Extensions Router — Student Fee Assignments, Concessions & Waivers,
Audit Logs, Structure Preview, and Enhanced 3-Workflow CSV Preview/Validation.
Mounted onto fee_api.router so all endpoints live under /api/v1/fees/*.
"""
from __future__ import annotations
import csv
import io
import uuid
from datetime import date, datetime, timezone
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import func

from db.session import get_db
from auth.dependencies import get_current_user, require_role
from models.user_db import UserDB
from models.student_db import StudentDB
from models.fee_structure_db import FeeStructureDB
from models.fee_payment_db import FeePaymentDB
from models.student_fee_assignment_db import StudentFeeAssignmentDB
from models.student_concession_db import StudentConcessionDB
from models.audit_log_db import AuditLogDB
from services.fee_ledger_service import resolve_effective_academic_year, compute_student_fee_ledger

router = APIRouter()


def _effective_school_id(current_user: UserDB, requested_school_id: Optional[str] = None) -> str:
    if requested_school_id and (current_user.role or "").strip().lower() == "superadmin":
        return str(requested_school_id)
    return str(current_user.school_id)


def log_fee_audit(
    db: Session,
    school_id: str,
    user: Optional[UserDB],
    action: str,
    resource_type: str,
    resource_id: Optional[str],
    details: Dict[str, Any],
) -> None:
    try:
        import json as _json
        safe_details = _json.loads(_json.dumps(details, default=str)) if details is not None else None
        entry = AuditLogDB(
            school_id=school_id,
            user_id=user.id if user else None,
            user_email=user.email if user else None,
            action=action,
            resource_type=resource_type,
            resource_id=str(resource_id) if resource_id else None,
            details=safe_details,
        )
        db.add(entry)
    except Exception:
        pass


def _build_error_csv(errors: List[Dict[str, Any]]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["row_number", "identifier", "error"])
    for err in errors:
        writer.writerow([err.get("row", ""), err.get("identifier", ""), err.get("error", "")])
    return buf.getvalue()


# ── Audit Logs ────────────────────────────────────────────────
@router.get("/audit-logs")
def list_fee_audit_logs(
    limit: int = 50,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    rows = (
        db.query(AuditLogDB)
        .filter(
            AuditLogDB.school_id == school_id,
            AuditLogDB.action.like("fee.%"),
        )
        .order_by(AuditLogDB.created_at.desc())
        .limit(min(limit, 200))
        .all()
    )
    return [
        {
            "id": str(r.id),
            "action": r.action,
            "resource_type": r.resource_type,
            "resource_id": r.resource_id,
            "user_email": r.user_email,
            "details": r.details,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


# ── Fee Structure Impact Preview ──────────────────────────────
@router.post("/structures/preview")
def preview_fee_structure_impact(
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    grades = payload.get("grades") or ([payload.get("grade")] if payload.get("grade") else [])
    target_section = (payload.get("target_section") or "ALL").strip().upper()
    applicability = (payload.get("applicability_type") or "MANDATORY").strip().upper()
    total_amount = float(payload.get("total_amount") or 0.0)
    installment_count = int(payload.get("installment_count") or 1)

    st_q = db.query(StudentDB).filter(StudentDB.school_id == school_id, StudentDB.is_active == True)
    if grades and "ALL" not in [str(g).upper() for g in grades]:
        norm_grades = [str(g).strip().upper() for g in grades if str(g).strip()]
        st_q = st_q.filter(func.upper(func.trim(StudentDB.grade)).in_(norm_grades))
    if target_section not in ("", "ALL"):
        st_q = st_q.filter(func.upper(func.trim(StudentDB.section)) == target_section)
    affected_students = st_q.count()

    effective_students = affected_students if applicability == "MANDATORY" else 0
    return {
        "applicability_type": applicability,
        "matching_class_students": affected_students,
        "auto_assigned_students": effective_students,
        "generated_installments": installment_count,
        "expected_collection": round(effective_students * total_amount, 2),
        "note": (
            f"Mandatory fee will automatically apply to {effective_students} students."
            if applicability == "MANDATORY"
            else "Optional/Activity/Individual fees never auto-apply to a class; assign enrolled students in Student Fee Assignments."
        ),
    }


# ── Student Fee Assignments ───────────────────────────────────
@router.get("/assignments")
def list_student_fee_assignments(
    academic_year: Optional[str] = None,
    grade: Optional[str] = None,
    section: Optional[str] = None,
    student_id: Optional[str] = None,
    fee_structure_id: Optional[str] = None,
    applicability_type: Optional[str] = None,
    include_inactive: bool = False,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    year_info = resolve_effective_academic_year(db, school_id, academic_year)
    target_year = year_info["effective_academic_year"]

    q = db.query(StudentFeeAssignmentDB).filter(
        StudentFeeAssignmentDB.school_id == school_id,
        StudentFeeAssignmentDB.academic_year == target_year,
    )
    if not include_inactive:
        q = q.filter(StudentFeeAssignmentDB.is_active == True)
    if student_id:
        q = q.filter(StudentFeeAssignmentDB.student_id == student_id)
    if fee_structure_id:
        q = q.filter(StudentFeeAssignmentDB.fee_structure_id == fee_structure_id)
    if applicability_type and applicability_type.upper() != "ALL":
        q = q.filter(StudentFeeAssignmentDB.assignment_type == applicability_type.upper())

    rows = q.order_by(StudentFeeAssignmentDB.created_at.desc()).all()
    students_map = {str(s.id): s for s in db.query(StudentDB).filter(StudentDB.school_id == school_id).all()}
    structs_map = {str(f.id): f for f in db.query(FeeStructureDB).filter(FeeStructureDB.school_id == school_id).all()}

    results = []
    for r in rows:
        st = students_map.get(str(r.student_id))
        fs = structs_map.get(str(r.fee_structure_id))
        if not st or not fs:
            continue
        if grade and grade.upper() != "ALL" and (st.grade or "").strip().upper() != grade.strip().upper():
            continue
        if section and section.upper() != "ALL" and (st.section or "").strip().upper() != section.strip().upper():
            continue
        results.append({
            "id": str(r.id),
            "student_id": str(r.student_id),
            "student_name": st.name,
            "admission_no": st.admission_no,
            "grade": st.grade,
            "section": st.section,
            "fee_structure_id": str(r.fee_structure_id),
            "fee_code": getattr(fs, "fee_code", None) or "",
            "fee_head": fs.fee_head,
            "installment_name": fs.installment_name,
            "structure_amount": fs.total_amount,
            "custom_amount": r.custom_amount,
            "proration_factor": r.proration_factor,
            "effective_amount": r.custom_amount if r.custom_amount is not None else round(fs.total_amount * (r.proration_factor or 1.0), 2),
            "assignment_type": r.assignment_type,
            "service_group_identifier": r.service_group_identifier or getattr(fs, "service_group_identifier", None) or "",
            "effective_start_date": r.effective_start_date,
            "effective_end_date": r.effective_end_date,
            "academic_year": r.academic_year,
            "is_active": r.is_active,
            "discontinued_at": r.discontinued_at.isoformat() if r.discontinued_at else None,
            "notes": r.notes,
        })
    return {"academic_year": target_year, "items": results}


@router.post("/assignments")
def create_student_fee_assignments(
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    student_ids = payload.get("student_ids") or ([payload.get("student_id")] if payload.get("student_id") else [])
    structure_ids = payload.get("fee_structure_ids") or ([payload.get("fee_structure_id")] if payload.get("fee_structure_id") else [])
    if not student_ids or not structure_ids:
        raise HTTPException(status_code=400, detail="student_ids and fee_structure_ids are required")

    custom_amount = payload.get("custom_amount")
    if custom_amount is not None and custom_amount != "":
        custom_amount = float(custom_amount)
        if custom_amount < 0:
            raise HTTPException(status_code=400, detail="custom_amount cannot be negative")
    else:
        custom_amount = None

    proration_factor = float(payload.get("proration_factor") or 1.0)
    if proration_factor <= 0 or proration_factor > 1.0:
        raise HTTPException(status_code=400, detail="proration_factor must be between 0 and 1")

    start_date = (payload.get("effective_start_date") or "").strip() or None
    end_date = (payload.get("effective_end_date") or "").strip() or None
    service_group = (payload.get("service_group_identifier") or "").strip() or None
    notes = (payload.get("notes") or "").strip() or None

    students = {
        str(s.id): s
        for s in db.query(StudentDB).filter(StudentDB.school_id == school_id, StudentDB.id.in_(student_ids)).all()
    }
    structs = {
        str(f.id): f
        for f in db.query(FeeStructureDB).filter(FeeStructureDB.school_id == school_id, FeeStructureDB.id.in_(structure_ids)).all()
    }
    if not students or not structs:
        raise HTTPException(status_code=404, detail="Valid students or fee structures not found in school")

    created = 0
    skipped = 0
    for sid in student_ids:
        st = students.get(str(sid))
        if not st:
            continue
        for fid in structure_ids:
            fs = structs.get(str(fid))
            if not fs:
                continue
            existing = (
                db.query(StudentFeeAssignmentDB)
                .filter(
                    StudentFeeAssignmentDB.school_id == school_id,
                    StudentFeeAssignmentDB.student_id == st.id,
                    StudentFeeAssignmentDB.fee_structure_id == fs.id,
                    StudentFeeAssignmentDB.academic_year == fs.academic_year,
                    StudentFeeAssignmentDB.is_active == True,
                )
                .first()
            )
            if existing:
                skipped += 1
                continue
            app_type = (getattr(fs, "applicability_type", None) or ("OPTIONAL_SERVICE" if fs.is_optional else "MANDATORY")).upper()
            asg = StudentFeeAssignmentDB(
                school_id=school_id,
                student_id=st.id,
                fee_structure_id=fs.id,
                academic_year=fs.academic_year,
                assignment_type=payload.get("assignment_type") or app_type,
                service_group_identifier=service_group or getattr(fs, "service_group_identifier", None),
                custom_amount=custom_amount,
                effective_start_date=start_date,
                effective_end_date=end_date,
                proration_factor=proration_factor,
                is_active=True,
                assigned_by=current_user.id,
                notes=notes,
            )
            db.add(asg)
            created += 1

    log_fee_audit(
        db,
        school_id,
        current_user,
        "fee.assignment.create",
        "student_fee_assignment",
        None,
        {"created": created, "skipped": skipped, "student_count": len(student_ids), "structure_count": len(structure_ids)},
    )
    db.commit()
    return {"status": "ok", "created": created, "skipped_duplicates": skipped}


@router.post("/assignments/{assignment_id}/discontinue")
def discontinue_student_fee_assignment(
    assignment_id: str,
    payload: dict = {},
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    asg = (
        db.query(StudentFeeAssignmentDB)
        .filter(StudentFeeAssignmentDB.id == assignment_id, StudentFeeAssignmentDB.school_id == school_id)
        .first()
    )
    if not asg:
        raise HTTPException(status_code=404, detail="Assignment not found")

    end_date = (payload.get("effective_end_date") or "").strip() or date.today().isoformat()
    asg.is_active = False
    asg.effective_end_date = end_date
    asg.discontinued_at = datetime.now(timezone.utc)
    if payload.get("notes"):
        asg.notes = payload.get("notes")

    log_fee_audit(
        db,
        school_id,
        current_user,
        "fee.assignment.discontinue",
        "student_fee_assignment",
        str(asg.id),
        {"student_id": str(asg.student_id), "fee_structure_id": str(asg.fee_structure_id), "effective_end_date": end_date},
    )
    db.commit()
    return {"status": "ok", "message": "Service discontinued; historical dues and receipts preserved."}


# ── Scholarships, Concessions & Adjustments ───────────────────
@router.get("/concessions")
def list_student_concessions(
    academic_year: Optional[str] = None,
    student_id: Optional[str] = None,
    concession_type: Optional[str] = None,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    year_info = resolve_effective_academic_year(db, school_id, academic_year)
    target_year = year_info["effective_academic_year"]

    q = db.query(StudentConcessionDB).filter(
        StudentConcessionDB.school_id == school_id,
        StudentConcessionDB.academic_year == target_year,
        StudentConcessionDB.is_active == True,
    )
    if student_id:
        q = q.filter(StudentConcessionDB.student_id == student_id)
    if concession_type and concession_type.upper() != "ALL":
        q = q.filter(StudentConcessionDB.concession_type == concession_type.upper())

    rows = q.order_by(StudentConcessionDB.created_at.desc()).all()
    students_map = {str(s.id): s for s in db.query(StudentDB).filter(StudentDB.school_id == school_id).all()}
    structs_map = {str(f.id): f for f in db.query(FeeStructureDB).filter(FeeStructureDB.school_id == school_id).all()}

    return {
        "academic_year": target_year,
        "items": [
            {
                "id": str(c.id),
                "student_id": str(c.student_id),
                "student_name": students_map[str(c.student_id)].name if str(c.student_id) in students_map else "",
                "admission_no": students_map[str(c.student_id)].admission_no if str(c.student_id) in students_map else "",
                "grade": students_map[str(c.student_id)].grade if str(c.student_id) in students_map else "",
                "fee_structure_id": str(c.fee_structure_id) if c.fee_structure_id else None,
                "fee_head": structs_map[str(c.fee_structure_id)].fee_head if c.fee_structure_id and str(c.fee_structure_id) in structs_map else "All Mandatory Fees",
                "installment_name": structs_map[str(c.fee_structure_id)].installment_name if c.fee_structure_id and str(c.fee_structure_id) in structs_map else "Session-wide",
                "academic_year": c.academic_year,
                "concession_type": c.concession_type,
                "calculation_mode": c.calculation_mode,
                "value": c.value,
                "reason": c.reason,
                "approved_by": c.approved_by,
                "effective_date": c.effective_date,
            }
            for c in rows
        ],
    }


@router.post("/concessions")
def create_student_concession(
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    student_id = payload.get("student_id")
    value = float(payload.get("value") or 0.0)
    reason = (payload.get("reason") or "").strip()
    if not student_id or value <= 0 or not reason:
        raise HTTPException(status_code=400, detail="student_id, positive value, and reason are required")

    st = db.query(StudentDB).filter(StudentDB.id == student_id, StudentDB.school_id == school_id).first()
    if not st:
        raise HTTPException(status_code=404, detail="Student not found in your school")

    fee_structure_id = payload.get("fee_structure_id") or None
    if fee_structure_id == "ALL":
        fee_structure_id = None
    if fee_structure_id:
        fs = db.query(FeeStructureDB).filter(FeeStructureDB.id == fee_structure_id, FeeStructureDB.school_id == school_id).first()
        if not fs:
            raise HTTPException(status_code=404, detail="Fee structure not found in your school")

    calc_mode = (payload.get("calculation_mode") or "FIXED").strip().upper()
    if calc_mode not in ("FIXED", "PERCENTAGE"):
        raise HTTPException(status_code=400, detail="calculation_mode must be FIXED or PERCENTAGE")
    if calc_mode == "PERCENTAGE" and value > 100:
        raise HTTPException(status_code=400, detail="Percentage concession cannot exceed 100%")

    year_info = resolve_effective_academic_year(db, school_id, payload.get("academic_year"))
    eff_year = year_info["effective_academic_year"]

    conc = StudentConcessionDB(
        school_id=school_id,
        student_id=st.id,
        fee_structure_id=fee_structure_id,
        academic_year=eff_year,
        concession_type=(payload.get("concession_type") or "CONCESSION").strip().upper(),
        calculation_mode=calc_mode,
        value=value,
        reason=reason,
        approved_by=(payload.get("approved_by") or current_user.full_name or current_user.email or "Principal"),
        approved_by_user_id=current_user.id,
        effective_date=(payload.get("effective_date") or date.today().isoformat()),
        is_active=True,
    )
    db.add(conc)
    db.flush()
    log_fee_audit(
        db,
        school_id,
        current_user,
        "fee.concession.create",
        "student_concession",
        str(conc.id),
        {"student_id": str(st.id), "concession_type": conc.concession_type, "calculation_mode": calc_mode, "value": value, "reason": reason},
    )
    db.commit()
    return {"status": "ok", "id": str(conc.id), "message": "Concession recorded."}


@router.delete("/concessions/{concession_id}")
def revoke_student_concession(
    concession_id: str,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    conc = db.query(StudentConcessionDB).filter(StudentConcessionDB.id == concession_id, StudentConcessionDB.school_id == school_id).first()
    if not conc:
        raise HTTPException(status_code=404, detail="Concession not found")
    conc.is_active = False
    log_fee_audit(db, school_id, current_user, "fee.concession.revoke", "student_concession", str(conc.id), {"student_id": str(conc.student_id)})
    db.commit()
    return {"status": "ok"}


# ── Enhanced 3-Workflow CSV Templates, Previews & Imports ──────
@router.get("/assignments/csv-template")
def download_assignments_csv_template(
    grade: Optional[str] = None,
    section: Optional[str] = None,
    academic_year: Optional[str] = None,
    fee_code: Optional[str] = None,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    year_info = resolve_effective_academic_year(db, school_id, academic_year)
    target_year = year_info["effective_academic_year"]

    st_q = db.query(StudentDB).filter(StudentDB.school_id == school_id, StudentDB.is_active == True)
    if grade and grade.upper() != "ALL":
        st_q = st_q.filter(func.upper(func.trim(StudentDB.grade)) == grade.strip().upper())
    if section and section.upper() != "ALL":
        st_q = st_q.filter(func.upper(func.trim(StudentDB.section)) == section.strip().upper())
    students = st_q.order_by(StudentDB.grade.asc(), StudentDB.section.asc(), StudentDB.name.asc()).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "admission_no", "student_name", "grade", "section",
        "fee_code", "academic_year", "service_group_identifier",
        "effective_start_date", "effective_end_date", "custom_amount",
        "proration_factor", "remove_assignment",
    ])
    for s in students:
        writer.writerow([
            s.admission_no, s.name, s.grade, s.section,
            fee_code or "", target_year, "",
            date.today().isoformat(), "", "", "1.0", "",
        ])

    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=student_fee_assignments_template.csv"},
    )


def _validate_assignment_rows(
    db: Session,
    school_id: str,
    raw_rows: List[Dict[str, Any]],
) -> Dict[str, Any]:
    students_by_adm = {
        (s.admission_no or "").strip().upper(): s
        for s in db.query(StudentDB).filter(StudentDB.school_id == school_id).all()
        if s.admission_no
    }
    structs = db.query(FeeStructureDB).filter(FeeStructureDB.school_id == school_id, FeeStructureDB.is_active == True).all()
    structs_by_code: Dict[str, List[FeeStructureDB]] = {}
    for fs in structs:
        code = (getattr(fs, "fee_code", None) or "").strip().upper()
        if code:
            structs_by_code.setdefault(code, []).append(fs)
        # Also allow matching by "FEE_HEAD|INSTALLMENT" or structure UUID
        structs_by_code.setdefault(str(fs.id).upper(), []).append(fs)

    valid_rows = []
    errors = []
    for idx, row in enumerate(raw_rows, start=2):
        adm = str(row.get("admission_no") or "").strip().upper()
        fcode = str(row.get("fee_code") or "").strip().upper()
        ayear = str(row.get("academic_year") or "").strip()
        remove_flag = str(row.get("remove_assignment") or "").strip().upper() == "YES"

        if not fcode and not remove_flag:
            # Blank optional column: skip safely without removing existing assignments
            continue

        st = students_by_adm.get(adm)
        if not st:
            errors.append({"row": idx, "identifier": adm or "(blank)", "error": f"Student admission_no '{adm}' not found"})
            continue

        matched_structs = [
            fs for fs in structs_by_code.get(fcode, [])
            if (not ayear or fs.academic_year == ayear) and (fs.grade in (st.grade, "ALL"))
        ]
        if not matched_structs:
            errors.append({"row": idx, "identifier": f"{adm}/{fcode}", "error": f"Fee code '{fcode}' not found for grade {st.grade} ({ayear or 'any year'})"})
            continue

        custom_amt_raw = str(row.get("custom_amount") or "").strip()
        custom_amt = None
        if custom_amt_raw:
            try:
                custom_amt = float(custom_amt_raw)
                if custom_amt < 0:
                    raise ValueError()
            except ValueError:
                errors.append({"row": idx, "identifier": f"{adm}/{fcode}", "error": f"Invalid custom_amount '{custom_amt_raw}'"})
                continue

        pror_raw = str(row.get("proration_factor") or "1.0").strip()
        try:
            pror = float(pror_raw or 1.0)
            if pror <= 0 or pror > 1.0:
                raise ValueError()
        except ValueError:
            errors.append({"row": idx, "identifier": f"{adm}/{fcode}", "error": f"Invalid proration_factor '{pror_raw}'"})
            continue

        for fs in matched_structs:
            dup = (
                db.query(StudentFeeAssignmentDB)
                .filter(
                    StudentFeeAssignmentDB.school_id == school_id,
                    StudentFeeAssignmentDB.student_id == st.id,
                    StudentFeeAssignmentDB.fee_structure_id == fs.id,
                    StudentFeeAssignmentDB.academic_year == fs.academic_year,
                    StudentFeeAssignmentDB.is_active == True,
                )
                .first()
            )
            valid_rows.append({
                "row": idx,
                "student_id": str(st.id),
                "admission_no": st.admission_no,
                "student_name": st.name,
                "grade": st.grade,
                "section": st.section,
                "fee_structure_id": str(fs.id),
                "fee_code": getattr(fs, "fee_code", None) or fcode,
                "fee_head": fs.fee_head,
                "installment_name": fs.installment_name,
                "academic_year": fs.academic_year,
                "service_group_identifier": str(row.get("service_group_identifier") or "").strip() or getattr(fs, "service_group_identifier", None) or "",
                "effective_start_date": str(row.get("effective_start_date") or "").strip() or None,
                "effective_end_date": str(row.get("effective_end_date") or "").strip() or None,
                "custom_amount": custom_amt,
                "proration_factor": pror,
                "remove_assignment": remove_flag,
                "is_duplicate": bool(dup and not remove_flag),
            })

    return {
        "valid_rows": valid_rows,
        "errors": errors,
        "error_csv": _build_error_csv(errors) if errors else "",
    }


# ── One-Time Individual Student Charge ────────────────────────
@router.post("/student/{student_id}/one-time-charge")
def create_one_time_student_charge(
    student_id: str,
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Create an individual one-time fee structure and assign it exclusively to one student."""
    school_id = _effective_school_id(current_user)
    st = db.query(StudentDB).filter(StudentDB.id == student_id, StudentDB.school_id == school_id).first()
    if not st:
        raise HTTPException(status_code=404, detail="Student not found in your school")

    fee_head = (payload.get("fee_head") or "").strip()
    amount = float(payload.get("amount") or payload.get("total_amount") or 0.0)
    due_date_str = (payload.get("due_date") or date.today().isoformat()).strip()
    installment_name = (payload.get("installment_name") or "One-Time Charge").strip()
    reason = (payload.get("notes") or payload.get("reason") or "Individual student charge").strip()

    if not fee_head or amount <= 0:
        raise HTTPException(status_code=400, detail="fee_head and positive amount are required")

    try:
        due_d = date.fromisoformat(due_date_str[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid due_date format (use YYYY-MM-DD)")

    year_info = resolve_effective_academic_year(db, school_id, payload.get("academic_year"))
    eff_year = year_info["effective_academic_year"]

    struct = FeeStructureDB(
        school_id=school_id,
        fee_code=(payload.get("fee_code") or f"IND-{str(uuid.uuid4())[:6].upper()}").strip(),
        academic_year=eff_year,
        grade=st.grade,
        target_section=st.section or "ALL",
        fee_head=fee_head,
        applicability_type="INDIVIDUAL",
        service_group_identifier=(payload.get("service_group_identifier") or "Individual").strip(),
        billing_frequency="ONE_TIME",
        total_amount=round(amount, 2),
        installment_name=installment_name,
        due_date=due_d,
        grace_period_days=int(payload.get("grace_period_days") or 7),
        late_fine_per_day=float(payload.get("late_fine_per_day") or 0.0),
        is_optional=True,
        is_active=True,
    )
    db.add(struct)
    db.flush()

    asg = StudentFeeAssignmentDB(
        school_id=school_id,
        student_id=st.id,
        fee_structure_id=struct.id,
        academic_year=eff_year,
        assignment_type="INDIVIDUAL",
        service_group_identifier=struct.service_group_identifier,
        custom_amount=round(amount, 2),
        effective_start_date=(payload.get("effective_start_date") or date.today().isoformat()),
        effective_end_date=None,
        proration_factor=1.0,
        is_active=True,
        assigned_by=current_user.id,
        notes=reason,
    )
    db.add(asg)
    log_fee_audit(
        db,
        school_id,
        current_user,
        "fee.one_time_charge.create",
        "student_fee_assignment",
        str(asg.id),
        {"student_id": str(st.id), "fee_head": fee_head, "amount": amount, "reason": reason},
    )
    db.commit()
    return {"status": "ok", "structure_id": str(struct.id), "assignment_id": str(asg.id), "message": f"Added ₹{amount:,.0f} {fee_head} for {st.name}."}


# ── Student Discounts / Concessions CSV Workflow ──────────────
@router.get("/concessions/csv-template")
def download_concessions_csv_template(
    grade: Optional[str] = None,
    section: Optional[str] = None,
    academic_year: Optional[str] = None,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    year_info = resolve_effective_academic_year(db, school_id, academic_year)
    target_year = year_info["effective_academic_year"]

    st_q = db.query(StudentDB).filter(StudentDB.school_id == school_id, StudentDB.is_active == True)
    if grade and grade.upper() != "ALL":
        st_q = st_q.filter(func.upper(func.trim(StudentDB.grade)) == grade.strip().upper())
    if section and section.upper() != "ALL":
        st_q = st_q.filter(func.upper(func.trim(StudentDB.section)) == section.strip().upper())
    students = st_q.order_by(StudentDB.grade.asc(), StudentDB.section.asc(), StudentDB.name.asc()).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "admission_no", "student_name", "grade", "section",
        "academic_year", "fee_code", "concession_type",
        "calculation_mode", "value", "reason", "approved_by", "effective_date",
    ])
    for s in students:
        writer.writerow([
            s.admission_no, s.name, s.grade, s.section,
            target_year, "", "CONCESSION", "FIXED", "", "", current_user.full_name or "Principal", date.today().isoformat(),
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=student_discounts_template.csv"},
    )


def _validate_concession_rows(db: Session, school_id: str, raw_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    students_by_adm = {
        (s.admission_no or "").strip().upper(): s
        for s in db.query(StudentDB).filter(StudentDB.school_id == school_id).all()
        if s.admission_no
    }
    structs = db.query(FeeStructureDB).filter(FeeStructureDB.school_id == school_id, FeeStructureDB.is_active == True).all()
    structs_by_code: Dict[str, FeeStructureDB] = {}
    for fs in structs:
        code = (getattr(fs, "fee_code", None) or "").strip().upper()
        if code:
            structs_by_code[code] = fs
        structs_by_code[str(fs.id).upper()] = fs

    valid_rows = []
    errors = []
    for idx, row in enumerate(raw_rows, start=2):
        adm = str(row.get("admission_no") or "").strip().upper()
        val_raw = str(row.get("value") or "").strip()
        if not val_raw:
            continue
        st = students_by_adm.get(adm)
        if not st:
            errors.append({"row": idx, "identifier": adm or "(blank)", "error": f"Student '{adm}' not found"})
            continue
        try:
            val = float(val_raw)
            if val <= 0:
                raise ValueError()
        except ValueError:
            errors.append({"row": idx, "identifier": adm, "error": f"Invalid discount value '{val_raw}'"})
            continue
        mode = str(row.get("calculation_mode") or "FIXED").strip().upper()
        if mode not in ("FIXED", "PERCENTAGE"):
            errors.append({"row": idx, "identifier": adm, "error": f"Invalid calculation_mode '{mode}' (use FIXED or PERCENTAGE)"})
            continue
        if mode == "PERCENTAGE" and val > 100:
            errors.append({"row": idx, "identifier": adm, "error": "Percentage discount cannot exceed 100%"})
            continue
        reason = str(row.get("reason") or "").strip()
        if not reason:
            errors.append({"row": idx, "identifier": adm, "error": "Approval reason is required"})
            continue
        fcode = str(row.get("fee_code") or "").strip().upper()
        fs = structs_by_code.get(fcode) if fcode else None
        if fcode and not fs:
            errors.append({"row": idx, "identifier": f"{adm}/{fcode}", "error": f"Fee code '{fcode}' not found"})
            continue

        ayear = str(row.get("academic_year") or "2026-27").strip()
        ctype = str(row.get("concession_type") or "CONCESSION").strip().upper()
        dup = bool(
            db.query(StudentConcessionDB).filter(
                StudentConcessionDB.school_id == school_id,
                StudentConcessionDB.student_id == st.id,
                StudentConcessionDB.academic_year == ayear,
                StudentConcessionDB.fee_structure_id == (fs.id if fs else None),
                StudentConcessionDB.concession_type == ctype,
                StudentConcessionDB.value == val,
                StudentConcessionDB.is_active == True,
            ).first()
        )
        valid_rows.append({
            "row": idx,
            "student_id": str(st.id),
            "admission_no": st.admission_no,
            "student_name": st.name,
            "academic_year": ayear,
            "fee_structure_id": str(fs.id) if fs else None,
            "fee_code": fcode,
            "concession_type": ctype,
            "calculation_mode": mode,
            "value": val,
            "reason": reason,
            "approved_by": str(row.get("approved_by") or "Principal").strip(),
            "effective_date": str(row.get("effective_date") or date.today().isoformat()).strip()[:10],
            "is_duplicate": dup,
        })
    return {"valid_rows": valid_rows, "errors": errors, "error_csv": _build_error_csv(errors) if errors else ""}


@router.post("/concessions/preview-csv")
async def preview_concessions_csv(
    file: UploadFile = File(...),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    raw = await file.read()
    text = raw.decode("utf-8-sig", errors="replace")
    return _validate_concession_rows(db, school_id, list(csv.DictReader(io.StringIO(text))))


@router.post("/concessions/import-csv")
async def import_concessions_csv(
    file: UploadFile = File(...),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    raw = await file.read()
    text = raw.decode("utf-8-sig", errors="replace")
    parsed = _validate_concession_rows(db, school_id, list(csv.DictReader(io.StringIO(text))))
    created = 0
    skipped_duplicates = 0
    for item in parsed["valid_rows"]:
        if item["is_duplicate"]:
            skipped_duplicates += 1
            continue
        db.add(StudentConcessionDB(
            school_id=school_id,
            student_id=item["student_id"],
            fee_structure_id=item["fee_structure_id"],
            academic_year=item["academic_year"],
            concession_type=item["concession_type"],
            calculation_mode=item["calculation_mode"],
            value=item["value"],
            reason=item["reason"],
            approved_by=item["approved_by"],
            approved_by_user_id=current_user.id,
            effective_date=item["effective_date"],
            is_active=True,
        ))
        created += 1
    log_fee_audit(db, school_id, current_user, "fee.concession.csv_import", "student_concession", None, {"created": created, "skipped_duplicates": skipped_duplicates})
    db.commit()
    return {"status": "ok", "created": created, "skipped_duplicates": skipped_duplicates, "errors": parsed["errors"], "error_csv": parsed["error_csv"]}


@router.post("/assignments/preview-csv")
async def preview_assignments_csv(
    file: UploadFile = File(...),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    raw = await file.read()
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    return _validate_assignment_rows(db, school_id, list(reader))


@router.post("/assignments/import-csv")
async def import_assignments_csv(
    file: Optional[UploadFile] = File(None),
    confirm_removals: bool = Query(False),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    if file is None:
        raise HTTPException(status_code=400, detail="CSV file is required")
    raw = await file.read()
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    parsed = _validate_assignment_rows(db, school_id, list(reader))

    created = 0
    skipped_duplicates = 0
    removed = 0
    for item in parsed["valid_rows"]:
        if item["remove_assignment"]:
            if not confirm_removals:
                continue
            existing = (
                db.query(StudentFeeAssignmentDB)
                .filter(
                    StudentFeeAssignmentDB.school_id == school_id,
                    StudentFeeAssignmentDB.student_id == item["student_id"],
                    StudentFeeAssignmentDB.fee_structure_id == item["fee_structure_id"],
                    StudentFeeAssignmentDB.is_active == True,
                )
                .first()
            )
            if existing:
                existing.is_active = False
                existing.discontinued_at = datetime.now(timezone.utc)
                existing.effective_end_date = item["effective_end_date"] or date.today().isoformat()
                removed += 1
            continue

        if item["is_duplicate"]:
            skipped_duplicates += 1
            continue

        fs = db.query(FeeStructureDB).filter(FeeStructureDB.id == item["fee_structure_id"]).first()
        app_type = (getattr(fs, "applicability_type", None) or "OPTIONAL_SERVICE").upper() if fs else "OPTIONAL_SERVICE"
        db.add(StudentFeeAssignmentDB(
            school_id=school_id,
            student_id=item["student_id"],
            fee_structure_id=item["fee_structure_id"],
            academic_year=item["academic_year"],
            assignment_type=app_type,
            service_group_identifier=item["service_group_identifier"] or None,
            custom_amount=item["custom_amount"],
            effective_start_date=item["effective_start_date"],
            effective_end_date=item["effective_end_date"],
            proration_factor=item["proration_factor"],
            is_active=True,
            assigned_by=current_user.id,
        ))
        created += 1

    log_fee_audit(
        db,
        school_id,
        current_user,
        "fee.assignment.csv_import",
        "student_fee_assignment",
        None,
        {"created": created, "skipped_duplicates": skipped_duplicates, "removed": removed, "errors": len(parsed["errors"])},
    )
    db.commit()
    return {
        "status": "ok",
        "created": created,
        "skipped_duplicates": skipped_duplicates,
        "removed": removed,
        "errors": parsed["errors"],
        "error_csv": parsed["error_csv"],
    }


@router.post("/structures/preview-csv")
async def preview_structures_csv(
    file: UploadFile = File(...),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    raw = await file.read()
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    valid_rows = []
    errors = []
    for idx, row in enumerate(reader, start=2):
        grade = str(row.get("grade") or "").strip()
        fee_head = str(row.get("fee_head") or "").strip()
        amt_raw = str(row.get("amount") or row.get("total_amount") or "").strip()
        due_raw = str(row.get("due_date") or "").strip()
        if not grade or not fee_head or not amt_raw or not due_raw:
            errors.append({"row": idx, "identifier": fee_head or "(blank)", "error": "grade, fee_head, amount, and due_date are required"})
            continue
        try:
            amt = float(amt_raw)
            if amt <= 0:
                raise ValueError()
        except ValueError:
            errors.append({"row": idx, "identifier": fee_head, "error": f"Invalid amount '{amt_raw}'"})
            continue
        try:
            date.fromisoformat(due_raw[:10])
        except ValueError:
            errors.append({"row": idx, "identifier": fee_head, "error": f"Invalid due_date '{due_raw}' (use YYYY-MM-DD)"})
            continue
        valid_rows.append({
            "row": idx,
            "fee_code": str(row.get("fee_code") or "").strip(),
            "academic_year": str(row.get("academic_year") or "2026-27").strip(),
            "grade": grade,
            "target_section": str(row.get("target_section") or "ALL").strip(),
            "fee_head": fee_head,
            "applicability_type": str(row.get("applicability_type") or "MANDATORY").strip().upper(),
            "service_group_identifier": str(row.get("service_group_identifier") or "").strip(),
            "billing_frequency": str(row.get("billing_frequency") or "QUARTERLY").strip().upper(),
            "installment_name": str(row.get("installment_name") or "Installment").strip(),
            "amount": amt,
            "due_date": due_raw[:10],
            "grace_period_days": int(float(row.get("grace_period_days") or 7)),
            "late_fine_per_day": float(row.get("late_fine_per_day") or 50),
            "max_fine": float(row["max_fine"]) if str(row.get("max_fine") or "").strip() else None,
        })
    return {
        "valid_rows": valid_rows,
        "errors": errors,
        "error_csv": _build_error_csv(errors) if errors else "",
    }


# ── One-Time Individual Student Charge ────────────────────────
@router.post("/student/{student_id}/one-time-charge")
def create_one_time_student_charge(
    student_id: str,
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Create an individual one-time fee structure and assign it exclusively to one student."""
    school_id = _effective_school_id(current_user)
    st = db.query(StudentDB).filter(StudentDB.id == student_id, StudentDB.school_id == school_id).first()
    if not st:
        raise HTTPException(status_code=404, detail="Student not found in your school")

    fee_head = (payload.get("fee_head") or "").strip()
    amount = float(payload.get("amount") or payload.get("total_amount") or 0.0)
    due_date_str = (payload.get("due_date") or date.today().isoformat()).strip()
    installment_name = (payload.get("installment_name") or "One-Time Charge").strip()
    reason = (payload.get("notes") or payload.get("reason") or "Individual student charge").strip()

    if not fee_head or amount <= 0:
        raise HTTPException(status_code=400, detail="fee_head and positive amount are required")

    try:
        due_d = date.fromisoformat(due_date_str[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid due_date format (use YYYY-MM-DD)")

    year_info = resolve_effective_academic_year(db, school_id, payload.get("academic_year"))
    eff_year = year_info["effective_academic_year"]

    struct = FeeStructureDB(
        school_id=school_id,
        fee_code=(payload.get("fee_code") or f"IND-{str(uuid.uuid4())[:6].upper()}").strip(),
        academic_year=eff_year,
        grade=st.grade,
        target_section=st.section or "ALL",
        fee_head=fee_head,
        applicability_type="INDIVIDUAL",
        service_group_identifier=(payload.get("service_group_identifier") or "Individual").strip(),
        billing_frequency="ONE_TIME",
        total_amount=round(amount, 2),
        installment_name=installment_name,
        due_date=due_d,
        grace_period_days=int(payload.get("grace_period_days") or 7),
        late_fine_per_day=float(payload.get("late_fine_per_day") or 0.0),
        is_optional=True,
        is_active=True,
    )
    db.add(struct)
    db.flush()

    asg = StudentFeeAssignmentDB(
        school_id=school_id,
        student_id=st.id,
        fee_structure_id=struct.id,
        academic_year=eff_year,
        assignment_type="INDIVIDUAL",
        service_group_identifier=struct.service_group_identifier,
        custom_amount=round(amount, 2),
        effective_start_date=(payload.get("effective_start_date") or date.today().isoformat()),
        effective_end_date=None,
        proration_factor=1.0,
        is_active=True,
        assigned_by=current_user.id,
        notes=reason,
    )
    db.add(asg)
    log_fee_audit(
        db,
        school_id,
        current_user,
        "fee.one_time_charge.create",
        "student_fee_assignment",
        str(asg.id),
        {"student_id": str(st.id), "fee_head": fee_head, "amount": amount, "reason": reason},
    )
    db.commit()
    return {"status": "ok", "structure_id": str(struct.id), "assignment_id": str(asg.id), "message": f"Added ₹{amount:,.0f} {fee_head} for {st.name}."}


# ── Student Discounts / Concessions CSV Workflow ──────────────
@router.get("/concessions/csv-template")
def download_concessions_csv_template(
    grade: Optional[str] = None,
    section: Optional[str] = None,
    academic_year: Optional[str] = None,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    year_info = resolve_effective_academic_year(db, school_id, academic_year)
    target_year = year_info["effective_academic_year"]

    st_q = db.query(StudentDB).filter(StudentDB.school_id == school_id, StudentDB.is_active == True)
    if grade and grade.upper() != "ALL":
        st_q = st_q.filter(func.upper(func.trim(StudentDB.grade)) == grade.strip().upper())
    if section and section.upper() != "ALL":
        st_q = st_q.filter(func.upper(func.trim(StudentDB.section)) == section.strip().upper())
    students = st_q.order_by(StudentDB.grade.asc(), StudentDB.section.asc(), StudentDB.name.asc()).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "admission_no", "student_name", "grade", "section",
        "academic_year", "fee_code", "concession_type",
        "calculation_mode", "value", "reason", "approved_by", "effective_date",
    ])
    for s in students:
        writer.writerow([
            s.admission_no, s.name, s.grade, s.section,
            target_year, "", "CONCESSION", "FIXED", "", "", current_user.full_name or "Principal", date.today().isoformat(),
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=student_discounts_template.csv"},
    )


def _validate_concession_rows(db: Session, school_id: str, raw_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    students_by_adm = {
        (s.admission_no or "").strip().upper(): s
        for s in db.query(StudentDB).filter(StudentDB.school_id == school_id).all()
        if s.admission_no
    }
    structs = db.query(FeeStructureDB).filter(FeeStructureDB.school_id == school_id, FeeStructureDB.is_active == True).all()
    structs_by_code: Dict[str, FeeStructureDB] = {}
    for fs in structs:
        code = (getattr(fs, "fee_code", None) or "").strip().upper()
        if code:
            structs_by_code[code] = fs
        structs_by_code[str(fs.id).upper()] = fs

    valid_rows = []
    errors = []
    for idx, row in enumerate(raw_rows, start=2):
        adm = str(row.get("admission_no") or "").strip().upper()
        val_raw = str(row.get("value") or "").strip()
        if not val_raw:
            continue
        st = students_by_adm.get(adm)
        if not st:
            errors.append({"row": idx, "identifier": adm or "(blank)", "error": f"Student '{adm}' not found"})
            continue
        try:
            val = float(val_raw)
            if val <= 0:
                raise ValueError()
        except ValueError:
            errors.append({"row": idx, "identifier": adm, "error": f"Invalid discount value '{val_raw}'"})
            continue
        mode = str(row.get("calculation_mode") or "FIXED").strip().upper()
        if mode not in ("FIXED", "PERCENTAGE"):
            errors.append({"row": idx, "identifier": adm, "error": f"Invalid calculation_mode '{mode}' (use FIXED or PERCENTAGE)"})
            continue
        if mode == "PERCENTAGE" and val > 100:
            errors.append({"row": idx, "identifier": adm, "error": "Percentage discount cannot exceed 100%"})
            continue
        reason = str(row.get("reason") or "").strip()
        if not reason:
            errors.append({"row": idx, "identifier": adm, "error": "Approval reason is required"})
            continue
        fcode = str(row.get("fee_code") or "").strip().upper()
        fs = structs_by_code.get(fcode) if fcode else None
        if fcode and not fs:
            errors.append({"row": idx, "identifier": f"{adm}/{fcode}", "error": f"Fee code '{fcode}' not found"})
            continue

        ayear = str(row.get("academic_year") or "2026-27").strip()
        ctype = str(row.get("concession_type") or "CONCESSION").strip().upper()
        dup = bool(
            db.query(StudentConcessionDB).filter(
                StudentConcessionDB.school_id == school_id,
                StudentConcessionDB.student_id == st.id,
                StudentConcessionDB.academic_year == ayear,
                StudentConcessionDB.fee_structure_id == (fs.id if fs else None),
                StudentConcessionDB.concession_type == ctype,
                StudentConcessionDB.value == val,
                StudentConcessionDB.is_active == True,
            ).first()
        )
        valid_rows.append({
            "row": idx,
            "student_id": str(st.id),
            "admission_no": st.admission_no,
            "student_name": st.name,
            "academic_year": ayear,
            "fee_structure_id": str(fs.id) if fs else None,
            "fee_code": fcode,
            "concession_type": ctype,
            "calculation_mode": mode,
            "value": val,
            "reason": reason,
            "approved_by": str(row.get("approved_by") or "Principal").strip(),
            "effective_date": str(row.get("effective_date") or date.today().isoformat()).strip()[:10],
            "is_duplicate": dup,
        })
    return {"valid_rows": valid_rows, "errors": errors, "error_csv": _build_error_csv(errors) if errors else ""}


@router.post("/concessions/preview-csv")
async def preview_concessions_csv(
    file: UploadFile = File(...),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    raw = await file.read()
    text = raw.decode("utf-8-sig", errors="replace")
    return _validate_concession_rows(db, school_id, list(csv.DictReader(io.StringIO(text))))


@router.post("/concessions/import-csv")
async def import_concessions_csv(
    file: UploadFile = File(...),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    raw = await file.read()
    text = raw.decode("utf-8-sig", errors="replace")
    parsed = _validate_concession_rows(db, school_id, list(csv.DictReader(io.StringIO(text))))
    created = 0
    skipped_duplicates = 0
    for item in parsed["valid_rows"]:
        if item["is_duplicate"]:
            skipped_duplicates += 1
            continue
        db.add(StudentConcessionDB(
            school_id=school_id,
            student_id=item["student_id"],
            fee_structure_id=item["fee_structure_id"],
            academic_year=item["academic_year"],
            concession_type=item["concession_type"],
            calculation_mode=item["calculation_mode"],
            value=item["value"],
            reason=item["reason"],
            approved_by=item["approved_by"],
            approved_by_user_id=current_user.id,
            effective_date=item["effective_date"],
            is_active=True,
        ))
        created += 1
    log_fee_audit(db, school_id, current_user, "fee.concession.csv_import", "student_concession", None, {"created": created, "skipped_duplicates": skipped_duplicates})
    db.commit()
    return {"status": "ok", "created": created, "skipped_duplicates": skipped_duplicates, "errors": parsed["errors"], "error_csv": parsed["error_csv"]}


# ── One-Time Individual Student Charge ────────────────────────
@router.post("/student/{student_id}/one-time-charge")
def create_one_time_student_charge(
    student_id: str,
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Create an individual one-time fee structure and assign it exclusively to one student."""
    school_id = _effective_school_id(current_user)
    st = db.query(StudentDB).filter(StudentDB.id == student_id, StudentDB.school_id == school_id).first()
    if not st:
        raise HTTPException(status_code=404, detail="Student not found in your school")

    fee_head = (payload.get("fee_head") or "").strip()
    amount = float(payload.get("amount") or payload.get("total_amount") or 0.0)
    due_date_str = (payload.get("due_date") or date.today().isoformat()).strip()
    installment_name = (payload.get("installment_name") or "One-Time Charge").strip()
    reason = (payload.get("notes") or payload.get("reason") or "Individual student charge").strip()

    if not fee_head or amount <= 0:
        raise HTTPException(status_code=400, detail="fee_head and positive amount are required")

    try:
        due_d = date.fromisoformat(due_date_str[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid due_date format (use YYYY-MM-DD)")

    year_info = resolve_effective_academic_year(db, school_id, payload.get("academic_year"))
    eff_year = year_info["effective_academic_year"]

    struct = FeeStructureDB(
        school_id=school_id,
        fee_code=(payload.get("fee_code") or f"IND-{str(uuid.uuid4())[:6].upper()}").strip(),
        academic_year=eff_year,
        grade=st.grade,
        target_section=st.section or "ALL",
        fee_head=fee_head,
        applicability_type="INDIVIDUAL",
        service_group_identifier=(payload.get("service_group_identifier") or "Individual").strip(),
        billing_frequency="ONE_TIME",
        total_amount=round(amount, 2),
        installment_name=installment_name,
        due_date=due_d,
        grace_period_days=int(payload.get("grace_period_days") or 7),
        late_fine_per_day=float(payload.get("late_fine_per_day") or 0.0),
        is_optional=True,
        is_active=True,
    )
    db.add(struct)
    db.flush()

    asg = StudentFeeAssignmentDB(
        school_id=school_id,
        student_id=st.id,
        fee_structure_id=struct.id,
        academic_year=eff_year,
        assignment_type="INDIVIDUAL",
        service_group_identifier=struct.service_group_identifier,
        custom_amount=round(amount, 2),
        effective_start_date=(payload.get("effective_start_date") or date.today().isoformat()),
        effective_end_date=None,
        proration_factor=1.0,
        is_active=True,
        assigned_by=current_user.id,
        notes=reason,
    )
    db.add(asg)
    log_fee_audit(
        db,
        school_id,
        current_user,
        "fee.one_time_charge.create",
        "student_fee_assignment",
        str(asg.id),
        {"student_id": str(st.id), "fee_head": fee_head, "amount": amount, "reason": reason},
    )
    db.commit()
    return {"status": "ok", "structure_id": str(struct.id), "assignment_id": str(asg.id), "message": f"Added ₹{amount:,.0f} {fee_head} for {st.name}."}


# ── Student Discounts / Concessions CSV Workflow ──────────────
@router.get("/concessions/csv-template")
def download_concessions_csv_template(
    grade: Optional[str] = None,
    section: Optional[str] = None,
    academic_year: Optional[str] = None,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    year_info = resolve_effective_academic_year(db, school_id, academic_year)
    target_year = year_info["effective_academic_year"]

    st_q = db.query(StudentDB).filter(StudentDB.school_id == school_id, StudentDB.is_active == True)
    if grade and grade.upper() != "ALL":
        st_q = st_q.filter(func.upper(func.trim(StudentDB.grade)) == grade.strip().upper())
    if section and section.upper() != "ALL":
        st_q = st_q.filter(func.upper(func.trim(StudentDB.section)) == section.strip().upper())
    students = st_q.order_by(StudentDB.grade.asc(), StudentDB.section.asc(), StudentDB.name.asc()).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "admission_no", "student_name", "grade", "section",
        "academic_year", "fee_code", "concession_type",
        "calculation_mode", "value", "reason", "approved_by", "effective_date",
    ])
    for s in students:
        writer.writerow([
            s.admission_no, s.name, s.grade, s.section,
            target_year, "", "CONCESSION", "FIXED", "", "", current_user.full_name or "Principal", date.today().isoformat(),
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=student_discounts_template.csv"},
    )


def _validate_concession_rows(db: Session, school_id: str, raw_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    students_by_adm = {
        (s.admission_no or "").strip().upper(): s
        for s in db.query(StudentDB).filter(StudentDB.school_id == school_id).all()
        if s.admission_no
    }
    structs = db.query(FeeStructureDB).filter(FeeStructureDB.school_id == school_id, FeeStructureDB.is_active == True).all()
    structs_by_code: Dict[str, FeeStructureDB] = {}
    for fs in structs:
        code = (getattr(fs, "fee_code", None) or "").strip().upper()
        if code:
            structs_by_code[code] = fs
        structs_by_code[str(fs.id).upper()] = fs

    valid_rows = []
    errors = []
    for idx, row in enumerate(raw_rows, start=2):
        adm = str(row.get("admission_no") or "").strip().upper()
        val_raw = str(row.get("value") or "").strip()
        if not val_raw:
            continue
        st = students_by_adm.get(adm)
        if not st:
            errors.append({"row": idx, "identifier": adm or "(blank)", "error": f"Student '{adm}' not found"})
            continue
        try:
            val = float(val_raw)
            if val <= 0:
                raise ValueError()
        except ValueError:
            errors.append({"row": idx, "identifier": adm, "error": f"Invalid discount value '{val_raw}'"})
            continue
        mode = str(row.get("calculation_mode") or "FIXED").strip().upper()
        if mode not in ("FIXED", "PERCENTAGE"):
            errors.append({"row": idx, "identifier": adm, "error": f"Invalid calculation_mode '{mode}' (use FIXED or PERCENTAGE)"})
            continue
        if mode == "PERCENTAGE" and val > 100:
            errors.append({"row": idx, "identifier": adm, "error": "Percentage discount cannot exceed 100%"})
            continue
        reason = str(row.get("reason") or "").strip()
        if not reason:
            errors.append({"row": idx, "identifier": adm, "error": "Approval reason is required"})
            continue
        fcode = str(row.get("fee_code") or "").strip().upper()
        fs = structs_by_code.get(fcode) if fcode else None
        if fcode and not fs:
            errors.append({"row": idx, "identifier": f"{adm}/{fcode}", "error": f"Fee code '{fcode}' not found"})
            continue

        ayear = str(row.get("academic_year") or "2026-27").strip()
        ctype = str(row.get("concession_type") or "CONCESSION").strip().upper()
        dup = bool(
            db.query(StudentConcessionDB).filter(
                StudentConcessionDB.school_id == school_id,
                StudentConcessionDB.student_id == st.id,
                StudentConcessionDB.academic_year == ayear,
                StudentConcessionDB.fee_structure_id == (fs.id if fs else None),
                StudentConcessionDB.concession_type == ctype,
                StudentConcessionDB.value == val,
                StudentConcessionDB.is_active == True,
            ).first()
        )
        valid_rows.append({
            "row": idx,
            "student_id": str(st.id),
            "admission_no": st.admission_no,
            "student_name": st.name,
            "academic_year": ayear,
            "fee_structure_id": str(fs.id) if fs else None,
            "fee_code": fcode,
            "concession_type": ctype,
            "calculation_mode": mode,
            "value": val,
            "reason": reason,
            "approved_by": str(row.get("approved_by") or "Principal").strip(),
            "effective_date": str(row.get("effective_date") or date.today().isoformat()).strip()[:10],
            "is_duplicate": dup,
        })
    return {"valid_rows": valid_rows, "errors": errors, "error_csv": _build_error_csv(errors) if errors else ""}


@router.post("/concessions/preview-csv")
async def preview_concessions_csv(
    file: UploadFile = File(...),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    raw = await file.read()
    text = raw.decode("utf-8-sig", errors="replace")
    return _validate_concession_rows(db, school_id, list(csv.DictReader(io.StringIO(text))))


@router.post("/concessions/import-csv")
async def import_concessions_csv(
    file: UploadFile = File(...),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    raw = await file.read()
    text = raw.decode("utf-8-sig", errors="replace")
    parsed = _validate_concession_rows(db, school_id, list(csv.DictReader(io.StringIO(text))))
    created = 0
    skipped_duplicates = 0
    for item in parsed["valid_rows"]:
        if item["is_duplicate"]:
            skipped_duplicates += 1
            continue
        db.add(StudentConcessionDB(
            school_id=school_id,
            student_id=item["student_id"],
            fee_structure_id=item["fee_structure_id"],
            academic_year=item["academic_year"],
            concession_type=item["concession_type"],
            calculation_mode=item["calculation_mode"],
            value=item["value"],
            reason=item["reason"],
            approved_by=item["approved_by"],
            approved_by_user_id=current_user.id,
            effective_date=item["effective_date"],
            is_active=True,
        ))
        created += 1
    log_fee_audit(db, school_id, current_user, "fee.concession.csv_import", "student_concession", None, {"created": created, "skipped_duplicates": skipped_duplicates})
    db.commit()
    return {"status": "ok", "created": created, "skipped_duplicates": skipped_duplicates, "errors": parsed["errors"], "error_csv": parsed["error_csv"]}


@router.post("/submissions/preview-csv")
async def preview_submissions_csv(
    file: UploadFile = File(...),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    raw = await file.read()
    text = raw.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    students_by_adm = {
        (s.admission_no or "").strip().upper(): s
        for s in db.query(StudentDB).filter(StudentDB.school_id == school_id).all()
        if s.admission_no
    }
    valid_rows = []
    errors = []
    for idx, row in enumerate(reader, start=2):
        adm = str(row.get("admission_no") or "").strip().upper()
        amt_raw = str(row.get("amount_paid") or "").strip()
        if not adm or not amt_raw:
            continue
        st = students_by_adm.get(adm)
        if not st:
            errors.append({"row": idx, "identifier": adm, "error": f"Student '{adm}' not found"})
            continue
        try:
            amt = float(amt_raw)
            if amt <= 0:
                raise ValueError()
        except ValueError:
            errors.append({"row": idx, "identifier": adm, "error": f"Invalid amount_paid '{amt_raw}'"})
            continue
        tx_ref = str(row.get("transaction_ref") or "").strip()
        is_dup = False
        if tx_ref:
            is_dup = bool(
                db.query(FeePaymentDB)
                .filter(
                    FeePaymentDB.school_id == school_id,
                    FeePaymentDB.student_id == st.id,
                    FeePaymentDB.transaction_ref == tx_ref,
                    FeePaymentDB.gateway_status == "COMPLETED",
                )
                .first()
            )
        valid_rows.append({
            "row": idx,
            "admission_no": st.admission_no,
            "student_name": st.name,
            "fee_head": str(row.get("fee_head") or "").strip(),
            "installment_name": str(row.get("installment_name") or "").strip(),
            "amount_paid": amt,
            "payment_mode": str(row.get("payment_mode") or "CASH").strip().upper(),
            "transaction_ref": tx_ref,
            "payment_date": str(row.get("payment_date") or date.today().isoformat()).strip(),
            "is_duplicate": is_dup,
        })
    return {
        "valid_rows": valid_rows,
        "errors": errors,
        "error_csv": _build_error_csv(errors) if errors else "",
    }


# ── One-Time Individual Student Charge ────────────────────────
@router.post("/student/{student_id}/one-time-charge")
def create_one_time_student_charge(
    student_id: str,
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Create an individual one-time fee structure and assign it exclusively to one student."""
    school_id = _effective_school_id(current_user)
    st = db.query(StudentDB).filter(StudentDB.id == student_id, StudentDB.school_id == school_id).first()
    if not st:
        raise HTTPException(status_code=404, detail="Student not found in your school")

    fee_head = (payload.get("fee_head") or "").strip()
    amount = float(payload.get("amount") or payload.get("total_amount") or 0.0)
    due_date_str = (payload.get("due_date") or date.today().isoformat()).strip()
    installment_name = (payload.get("installment_name") or "One-Time Charge").strip()
    reason = (payload.get("notes") or payload.get("reason") or "Individual student charge").strip()

    if not fee_head or amount <= 0:
        raise HTTPException(status_code=400, detail="fee_head and positive amount are required")

    try:
        due_d = date.fromisoformat(due_date_str[:10])
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid due_date format (use YYYY-MM-DD)")

    year_info = resolve_effective_academic_year(db, school_id, payload.get("academic_year"))
    eff_year = year_info["effective_academic_year"]

    struct = FeeStructureDB(
        school_id=school_id,
        fee_code=(payload.get("fee_code") or f"IND-{str(uuid.uuid4())[:6].upper()}").strip(),
        academic_year=eff_year,
        grade=st.grade,
        target_section=st.section or "ALL",
        fee_head=fee_head,
        applicability_type="INDIVIDUAL",
        service_group_identifier=(payload.get("service_group_identifier") or "Individual").strip(),
        billing_frequency="ONE_TIME",
        total_amount=round(amount, 2),
        installment_name=installment_name,
        due_date=due_d,
        grace_period_days=int(payload.get("grace_period_days") or 7),
        late_fine_per_day=float(payload.get("late_fine_per_day") or 0.0),
        is_optional=True,
        is_active=True,
    )
    db.add(struct)
    db.flush()

    asg = StudentFeeAssignmentDB(
        school_id=school_id,
        student_id=st.id,
        fee_structure_id=struct.id,
        academic_year=eff_year,
        assignment_type="INDIVIDUAL",
        service_group_identifier=struct.service_group_identifier,
        custom_amount=round(amount, 2),
        effective_start_date=(payload.get("effective_start_date") or date.today().isoformat()),
        effective_end_date=None,
        proration_factor=1.0,
        is_active=True,
        assigned_by=current_user.id,
        notes=reason,
    )
    db.add(asg)
    log_fee_audit(
        db,
        school_id,
        current_user,
        "fee.one_time_charge.create",
        "student_fee_assignment",
        str(asg.id),
        {"student_id": str(st.id), "fee_head": fee_head, "amount": amount, "reason": reason},
    )
    db.commit()
    return {"status": "ok", "structure_id": str(struct.id), "assignment_id": str(asg.id), "message": f"Added ₹{amount:,.0f} {fee_head} for {st.name}."}


# ── Student Discounts / Concessions CSV Workflow ──────────────
@router.get("/concessions/csv-template")
def download_concessions_csv_template(
    grade: Optional[str] = None,
    section: Optional[str] = None,
    academic_year: Optional[str] = None,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    year_info = resolve_effective_academic_year(db, school_id, academic_year)
    target_year = year_info["effective_academic_year"]

    st_q = db.query(StudentDB).filter(StudentDB.school_id == school_id, StudentDB.is_active == True)
    if grade and grade.upper() != "ALL":
        st_q = st_q.filter(func.upper(func.trim(StudentDB.grade)) == grade.strip().upper())
    if section and section.upper() != "ALL":
        st_q = st_q.filter(func.upper(func.trim(StudentDB.section)) == section.strip().upper())
    students = st_q.order_by(StudentDB.grade.asc(), StudentDB.section.asc(), StudentDB.name.asc()).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "admission_no", "student_name", "grade", "section",
        "academic_year", "fee_code", "concession_type",
        "calculation_mode", "value", "reason", "approved_by", "effective_date",
    ])
    for s in students:
        writer.writerow([
            s.admission_no, s.name, s.grade, s.section,
            target_year, "", "CONCESSION", "FIXED", "", "", current_user.full_name or "Principal", date.today().isoformat(),
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=student_discounts_template.csv"},
    )


def _validate_concession_rows(db: Session, school_id: str, raw_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    students_by_adm = {
        (s.admission_no or "").strip().upper(): s
        for s in db.query(StudentDB).filter(StudentDB.school_id == school_id).all()
        if s.admission_no
    }
    structs = db.query(FeeStructureDB).filter(FeeStructureDB.school_id == school_id, FeeStructureDB.is_active == True).all()
    structs_by_code: Dict[str, FeeStructureDB] = {}
    for fs in structs:
        code = (getattr(fs, "fee_code", None) or "").strip().upper()
        if code:
            structs_by_code[code] = fs
        structs_by_code[str(fs.id).upper()] = fs

    valid_rows = []
    errors = []
    for idx, row in enumerate(raw_rows, start=2):
        adm = str(row.get("admission_no") or "").strip().upper()
        val_raw = str(row.get("value") or "").strip()
        if not val_raw:
            continue
        st = students_by_adm.get(adm)
        if not st:
            errors.append({"row": idx, "identifier": adm or "(blank)", "error": f"Student '{adm}' not found"})
            continue
        try:
            val = float(val_raw)
            if val <= 0:
                raise ValueError()
        except ValueError:
            errors.append({"row": idx, "identifier": adm, "error": f"Invalid discount value '{val_raw}'"})
            continue
        mode = str(row.get("calculation_mode") or "FIXED").strip().upper()
        if mode not in ("FIXED", "PERCENTAGE"):
            errors.append({"row": idx, "identifier": adm, "error": f"Invalid calculation_mode '{mode}' (use FIXED or PERCENTAGE)"})
            continue
        if mode == "PERCENTAGE" and val > 100:
            errors.append({"row": idx, "identifier": adm, "error": "Percentage discount cannot exceed 100%"})
            continue
        reason = str(row.get("reason") or "").strip()
        if not reason:
            errors.append({"row": idx, "identifier": adm, "error": "Approval reason is required"})
            continue
        fcode = str(row.get("fee_code") or "").strip().upper()
        fs = structs_by_code.get(fcode) if fcode else None
        if fcode and not fs:
            errors.append({"row": idx, "identifier": f"{adm}/{fcode}", "error": f"Fee code '{fcode}' not found"})
            continue

        ayear = str(row.get("academic_year") or "2026-27").strip()
        ctype = str(row.get("concession_type") or "CONCESSION").strip().upper()
        dup = bool(
            db.query(StudentConcessionDB).filter(
                StudentConcessionDB.school_id == school_id,
                StudentConcessionDB.student_id == st.id,
                StudentConcessionDB.academic_year == ayear,
                StudentConcessionDB.fee_structure_id == (fs.id if fs else None),
                StudentConcessionDB.concession_type == ctype,
                StudentConcessionDB.value == val,
                StudentConcessionDB.is_active == True,
            ).first()
        )
        valid_rows.append({
            "row": idx,
            "student_id": str(st.id),
            "admission_no": st.admission_no,
            "student_name": st.name,
            "academic_year": ayear,
            "fee_structure_id": str(fs.id) if fs else None,
            "fee_code": fcode,
            "concession_type": ctype,
            "calculation_mode": mode,
            "value": val,
            "reason": reason,
            "approved_by": str(row.get("approved_by") or "Principal").strip(),
            "effective_date": str(row.get("effective_date") or date.today().isoformat()).strip()[:10],
            "is_duplicate": dup,
        })
    return {"valid_rows": valid_rows, "errors": errors, "error_csv": _build_error_csv(errors) if errors else ""}


@router.post("/concessions/preview-csv")
async def preview_concessions_csv(
    file: UploadFile = File(...),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    raw = await file.read()
    text = raw.decode("utf-8-sig", errors="replace")
    return _validate_concession_rows(db, school_id, list(csv.DictReader(io.StringIO(text))))


@router.post("/concessions/import-csv")
async def import_concessions_csv(
    file: UploadFile = File(...),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    school_id = _effective_school_id(current_user)
    raw = await file.read()
    text = raw.decode("utf-8-sig", errors="replace")
    parsed = _validate_concession_rows(db, school_id, list(csv.DictReader(io.StringIO(text))))
    created = 0
    skipped_duplicates = 0
    for item in parsed["valid_rows"]:
        if item["is_duplicate"]:
            skipped_duplicates += 1
            continue
        db.add(StudentConcessionDB(
            school_id=school_id,
            student_id=item["student_id"],
            fee_structure_id=item["fee_structure_id"],
            academic_year=item["academic_year"],
            concession_type=item["concession_type"],
            calculation_mode=item["calculation_mode"],
            value=item["value"],
            reason=item["reason"],
            approved_by=item["approved_by"],
            approved_by_user_id=current_user.id,
            effective_date=item["effective_date"],
            is_active=True,
        ))
        created += 1
    log_fee_audit(db, school_id, current_user, "fee.concession.csv_import", "student_concession", None, {"created": created, "skipped_duplicates": skipped_duplicates})
    db.commit()
    return {"status": "ok", "created": created, "skipped_duplicates": skipped_duplicates, "errors": parsed["errors"], "error_csv": parsed["error_csv"]}
