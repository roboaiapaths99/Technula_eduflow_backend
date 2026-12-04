"""
Unified CSV / Excel Preview & Commit API for all 4 Fee Management workflows:
- structures (Fee Structures)
- submissions (Fee Payment Submissions)
- assignments (Additional Fee Assignments)
- discounts (Student Discounts & Concessions)
"""
from __future__ import annotations
import csv
import io
from datetime import date, datetime, timezone
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Form
from sqlalchemy.orm import Session

from db.session import get_db
from auth.dependencies import get_current_user, require_role
from models.user_db import UserDB
from models.student_db import StudentDB
from models.fee_structure_db import FeeStructureDB
from models.fee_payment_db import FeePaymentDB
from models.school_payment_config_db import SchoolPaymentConfigDB
from models.student_fee_assignment_db import StudentFeeAssignmentDB
from models.student_concession_db import StudentConcessionDB
from .fee_extensions_api import log_fee_audit, _build_error_csv

router = APIRouter()


def _eff_school_id(current_user: UserDB) -> str:
    return str(current_user.school_id)


def _parse_date_flex(raw: Any) -> date:
    s = str(raw or "").strip()
    if not s:
        raise ValueError("Empty date")
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:10], fmt).date()
        except ValueError:
            pass
    raise ValueError(f"Invalid date '{s}' (use YYYY-MM-DD)")


def _validate_rows_for_op(
    db: Session,
    school_id: str,
    operation: str,
    raw_rows: List[Dict[str, Any]],
    replace_existing: bool = True,
) -> Dict[str, Any]:
    op = (operation or "").strip().lower()
    evaluated: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []

    students = db.query(StudentDB).filter(StudentDB.school_id == school_id).all()
    by_adm = {(s.admission_no or "").strip().upper(): s for s in students if s.admission_no}
    structs = db.query(FeeStructureDB).filter(FeeStructureDB.school_id == school_id, FeeStructureDB.is_active == True).all()

    if op == "structures":
        columns = ["fee_code", "academic_year", "grade", "fee_head", "applicability_type", "installment_name", "amount", "due_date", "grace_period_days", "late_fine_per_day"]
        existing_map = {
            (str(f.grade).strip().upper(), f.academic_year.strip(), f.fee_head.strip().lower(), f.installment_name.strip().lower()): f
            for f in structs
        }
        for idx, r in enumerate(raw_rows, start=2):
            grade = str(r.get("grade") or r.get("class") or "").strip()
            ayear = str(r.get("academic_year") or "2026-27").strip()
            fee_head = str(r.get("fee_head") or r.get("head") or "").strip()
            inst = str(r.get("installment_name") or r.get("installment") or "Installment").strip()
            amt_raw = str(r.get("amount") or r.get("total_amount") or "").strip()
            due_raw = str(r.get("due_date") or "").strip()
            is_opt_raw = str(r.get("is_optional") or "").strip().lower()
            app_raw = str(r.get("applicability_type") or r.get("applicability") or "").strip().upper()
            if not app_raw:
                app_raw = "OPTIONAL_SERVICE" if is_opt_raw in ("1", "true", "yes", "optional") else "MANDATORY"
            elif app_raw in ("OPTIONAL", "SELECTED", "SELECTED_STUDENTS"):
                app_raw = "OPTIONAL_SERVICE"
            elif app_raw in ("ALL", "ALL_STUDENTS"):
                app_raw = "MANDATORY"

            data = {
                "fee_code": str(r.get("fee_code") or "").strip(),
                "academic_year": ayear,
                "grade": grade,
                "target_section": str(r.get("target_section") or "ALL").strip(),
                "fee_head": fee_head,
                "applicability_type": app_raw,
                "service_group_identifier": str(r.get("service_group_identifier") or "").strip(),
                "installment_name": inst,
                "amount": amt_raw,
                "due_date": due_raw,
                "grace_period_days": str(r.get("grace_period_days") or "7").strip(),
                "late_fine_per_day": str(r.get("late_fine_per_day") or "50").strip(),
            }

            err = ""
            amt_val = 0.0
            if not grade or not fee_head or not amt_raw or not due_raw:
                err = "grade, fee_head, amount, and due_date are required"
            else:
                try:
                    amt_val = float(amt_raw)
                    if amt_val <= 0:
                        err = "amount must be positive"
                except ValueError:
                    err = f"Invalid amount '{amt_raw}'"
                if not err:
                    try:
                        data["due_date"] = _parse_date_flex(due_raw).isoformat()
                    except ValueError as ex:
                        err = str(ex)

            if err:
                status = "invalid"
                errors.append({"row": idx, "identifier": fee_head or grade or f"Row {idx}", "error": err})
            else:
                data["amount"] = round(amt_val, 2)
                key = (grade.upper(), ayear, fee_head.lower(), inst.lower())
                if key in existing_map:
                    status = "valid_update" if replace_existing else "duplicate"
                else:
                    status = "valid_new"
            evaluated.append({"row_number": idx, "status": status, "error": err, "included": status in ("valid_new", "valid_update"), "data": data})

    elif op == "submissions":
        columns = ["admission_no", "student_name", "grade", "fee_head", "installment_name", "amount_paid", "payment_mode", "payment_date", "transaction_ref"]
        for idx, r in enumerate(raw_rows, start=2):
            adm = str(r.get("admission_no") or r.get("adm_no") or "").strip().upper()
            amt_raw = str(r.get("amount_paid") or "").strip()
            if not adm and not amt_raw:
                continue
            st = by_adm.get(adm)
            tx_ref = str(r.get("transaction_ref") or r.get("ref") or "").strip()
            pay_mode = str(r.get("payment_mode") or r.get("mode") or "CASH").strip().upper()
            pay_date_raw = str(r.get("payment_date") or r.get("date") or date.today().isoformat()).strip()
            data = {
                "admission_no": adm,
                "student_name": st.name if st else str(r.get("student_name") or "").strip(),
                "grade": st.grade if st else str(r.get("grade") or "").strip(),
                "fee_head": str(r.get("fee_head") or r.get("head") or "").strip(),
                "installment_name": str(r.get("installment_name") or r.get("installment") or "").strip(),
                "amount_paid": amt_raw,
                "payment_mode": pay_mode,
                "payment_date": pay_date_raw,
                "transaction_ref": tx_ref,
                "remarks": str(r.get("remarks") or "Class-wise bulk fee upload").strip(),
            }
            err = ""
            amt_val = 0.0
            if not st:
                err = f"Student admission_no '{adm}' not found"
            else:
                try:
                    amt_val = float(amt_raw)
                    if amt_val <= 0:
                        err = "amount_paid must be positive"
                except ValueError:
                    err = f"Invalid amount_paid '{amt_raw}'"
                if not err:
                    try:
                        data["payment_date"] = _parse_date_flex(pay_date_raw).isoformat()
                    except ValueError as ex:
                        err = str(ex)

            if err:
                status = "invalid"
                errors.append({"row": idx, "identifier": adm or f"Row {idx}", "error": err})
            else:
                data["amount_paid"] = round(amt_val, 2)
                is_dup = False
                if tx_ref:
                    is_dup = bool(
                        db.query(FeePaymentDB).filter(
                            FeePaymentDB.school_id == school_id,
                            FeePaymentDB.student_id == st.id,
                            FeePaymentDB.transaction_ref == tx_ref,
                            FeePaymentDB.gateway_status == "COMPLETED",
                        ).first()
                    )
                status = "duplicate" if is_dup else "valid_new"
            evaluated.append({"row_number": idx, "status": status, "error": err, "included": status == "valid_new", "data": data})

    elif op == "assignments":
        columns = ["admission_no", "student_name", "grade", "fee_code", "academic_year", "service_group_identifier", "effective_start_date", "effective_end_date", "custom_amount", "remove_assignment"]
        structs_by_code: Dict[str, List[FeeStructureDB]] = {}
        for fs in structs:
            code = (getattr(fs, "fee_code", None) or "").strip().upper()
            if code:
                structs_by_code.setdefault(code, []).append(fs)
            structs_by_code.setdefault(str(fs.id).upper(), []).append(fs)
            structs_by_code.setdefault(fs.fee_head.strip().upper(), []).append(fs)

        for idx, r in enumerate(raw_rows, start=2):
            adm = str(r.get("admission_no") or "").strip().upper()
            fcode = str(r.get("fee_code") or "").strip().upper()
            remove_flag = str(r.get("remove_assignment") or "").strip().upper() == "YES"
            if not fcode and not remove_flag:
                continue
            st = by_adm.get(adm)
            ayear = str(r.get("academic_year") or "2026-27").strip()
            custom_raw = str(r.get("custom_amount") or "").strip()
            data = {
                "admission_no": adm,
                "student_name": st.name if st else str(r.get("student_name") or "").strip(),
                "grade": st.grade if st else str(r.get("grade") or "").strip(),
                "fee_code": fcode,
                "academic_year": ayear,
                "service_group_identifier": str(r.get("service_group_identifier") or "").strip(),
                "effective_start_date": str(r.get("effective_start_date") or "").strip(),
                "effective_end_date": str(r.get("effective_end_date") or "").strip(),
                "custom_amount": custom_raw,
                "proration_factor": str(r.get("proration_factor") or "1.0").strip(),
                "remove_assignment": "YES" if remove_flag else "",
            }
            err = ""
            matched = []
            if not st:
                err = f"Student '{adm}' not found"
            else:
                matched = [fs for fs in structs_by_code.get(fcode, []) if fs.academic_year == ayear and fs.grade in (st.grade, "ALL")]
                if not matched:
                    err = f"Fee code/head '{fcode}' not found for grade {st.grade} ({ayear})"
                elif custom_raw:
                    try:
                        if float(custom_raw) < 0:
                            err = "custom_amount cannot be negative"
                    except ValueError:
                        err = f"Invalid custom_amount '{custom_raw}'"

            if err:
                status = "invalid"
                errors.append({"row": idx, "identifier": f"{adm}/{fcode}", "error": err})
            else:
                dup = bool(
                    db.query(StudentFeeAssignmentDB).filter(
                        StudentFeeAssignmentDB.school_id == school_id,
                        StudentFeeAssignmentDB.student_id == st.id,
                        StudentFeeAssignmentDB.fee_structure_id == matched[0].id,
                        StudentFeeAssignmentDB.academic_year == ayear,
                        StudentFeeAssignmentDB.is_active == True,
                    ).first()
                )
                status = "valid_update" if remove_flag else ("duplicate" if dup else "valid_new")
            evaluated.append({"row_number": idx, "status": status, "error": err, "included": status in ("valid_new", "valid_update"), "data": data})

    elif op == "discounts":
        columns = ["admission_no", "student_name", "academic_year", "fee_code", "concession_type", "calculation_mode", "value", "reason", "approved_by", "effective_date"]
        structs_by_code = {}
        for fs in structs:
            code = (getattr(fs, "fee_code", None) or "").strip().upper()
            if code:
                structs_by_code[code] = fs
            structs_by_code[str(fs.id).upper()] = fs

        for idx, r in enumerate(raw_rows, start=2):
            adm = str(r.get("admission_no") or "").strip().upper()
            val_raw = str(r.get("value") or "").strip()
            if not val_raw:
                continue
            st = by_adm.get(adm)
            fcode = str(r.get("fee_code") or "").strip().upper()
            mode = str(r.get("calculation_mode") or "FIXED").strip().upper()
            ctype = str(r.get("concession_type") or "CONCESSION").strip().upper()
            ayear = str(r.get("academic_year") or "2026-27").strip()
            reason = str(r.get("reason") or "").strip()
            data = {
                "admission_no": adm,
                "student_name": st.name if st else str(r.get("student_name") or "").strip(),
                "academic_year": ayear,
                "fee_code": fcode,
                "concession_type": ctype,
                "calculation_mode": mode,
                "value": val_raw,
                "reason": reason,
                "approved_by": str(r.get("approved_by") or "Principal").strip(),
                "effective_date": str(r.get("effective_date") or date.today().isoformat()).strip()[:10],
            }
            err = ""
            val_num = 0.0
            fs = structs_by_code.get(fcode) if fcode else None
            if not st:
                err = f"Student '{adm}' not found"
            else:
                try:
                    val_num = float(val_raw)
                    if val_num <= 0:
                        err = "Discount value must be positive"
                except ValueError:
                    err = f"Invalid value '{val_raw}'"
                if not err and mode not in ("FIXED", "PERCENTAGE"):
                    err = f"Invalid mode '{mode}' (FIXED or PERCENTAGE)"
                if not err and mode == "PERCENTAGE" and val_num > 100:
                    err = "Percentage cannot exceed 100%"
                if not err and not reason:
                    err = "Approval reason is required"
                if not err and fcode and not fs:
                    err = f"Fee code '{fcode}' not found"

            if err:
                status = "invalid"
                errors.append({"row": idx, "identifier": adm or f"Row {idx}", "error": err})
            else:
                data["value"] = round(val_num, 2)
                dup = bool(
                    db.query(StudentConcessionDB).filter(
                        StudentConcessionDB.school_id == school_id,
                        StudentConcessionDB.student_id == st.id,
                        StudentConcessionDB.academic_year == ayear,
                        StudentConcessionDB.fee_structure_id == (fs.id if fs else None),
                        StudentConcessionDB.concession_type == ctype,
                        StudentConcessionDB.value == val_num,
                        StudentConcessionDB.is_active == True,
                    ).first()
                )
                status = "duplicate" if dup else "valid_new"
            evaluated.append({"row_number": idx, "status": status, "error": err, "included": status == "valid_new", "data": data})
    else:
        raise HTTPException(status_code=400, detail=f"Unsupported preview operation '{op}'")

    total_amount = 0.0
    for row in evaluated:
        if row["status"] in ("valid_new", "valid_update"):
            amt_key = "amount" if op == "structures" else ("amount_paid" if op == "submissions" else ("value" if op == "discounts" else "custom_amount"))
            try:
                total_amount += float(row["data"].get(amt_key) or 0.0)
            except Exception:
                pass

    return {
        "operation": op,
        "columns": columns,
        "summary": {
            "total": len(evaluated),
            "valid": sum(1 for x in evaluated if x["status"] in ("valid_new", "valid_update")),
            "invalid": sum(1 for x in evaluated if x["status"] == "invalid"),
            "duplicates": sum(1 for x in evaluated if x["status"] == "duplicate"),
            "updates": sum(1 for x in evaluated if x["status"] == "valid_update"),
            "new": sum(1 for x in evaluated if x["status"] == "valid_new"),
            "total_amount": round(total_amount, 2),
        },
        "rows": evaluated,
        "errors": errors,
        "error_csv": _build_error_csv(errors) if errors else "",
    }


@router.post("/csv/preview")
async def unified_csv_preview(
    operation: str = Form(...),
    replace_existing: bool = Form(True),
    file: UploadFile = File(...),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    from .fee_api import _read_tabular_rows
    school_id = _eff_school_id(current_user)
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")
    parsed_rows = _read_tabular_rows(raw, getattr(file, "filename", "") or "upload.csv")
    res = _validate_rows_for_op(db, school_id, operation, parsed_rows, replace_existing=replace_existing)
    res["filename"] = getattr(file, "filename", "") or "upload.csv"
    return res


@router.post("/csv/commit")
def unified_csv_commit(
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    from .fee_api import generate_receipt_number
    school_id = _eff_school_id(current_user)
    op = (payload.get("operation") or "").strip().lower()
    raw_items = payload.get("rows") or []
    replace_existing = bool(payload.get("replace_existing", True))
    confirm_removals = bool(payload.get("confirm_removals", False))

    included_data = [r.get("data", r) for r in raw_items if r.get("included", True)]
    revalidated = _validate_rows_for_op(db, school_id, op, included_data, replace_existing=replace_existing)

    created = 0
    updated = 0
    skipped = 0
    rejected = 0
    commit_errors: List[Dict[str, Any]] = []

    students_by_adm = {(s.admission_no or "").strip().upper(): s for s in db.query(StudentDB).filter(StudentDB.school_id == school_id).all() if s.admission_no}
    structs = db.query(FeeStructureDB).filter(FeeStructureDB.school_id == school_id, FeeStructureDB.is_active == True).all()

    config = db.query(SchoolPaymentConfigDB).filter(SchoolPaymentConfigDB.school_id == school_id).first()
    prefix = config.receipt_prefix if config else "RCP"

    for row in revalidated["rows"]:
        st_status = row["status"]
        d = row["data"]
        if st_status == "invalid":
            rejected += 1
            commit_errors.append({"row": row["row_number"], "identifier": d.get("admission_no") or d.get("fee_head") or "", "error": row["error"]})
            continue
        if st_status == "duplicate":
            skipped += 1
            continue

        if op == "structures":
            existing = next(
                (f for f in structs if f.grade.strip().upper() == d["grade"].upper() and f.academic_year == d["academic_year"] and f.fee_head.lower() == d["fee_head"].lower() and f.installment_name.lower() == d["installment_name"].lower()),
                None,
            )
            app_type = d["applicability_type"]
            is_opt = app_type != "MANDATORY"
            due_d = _parse_date_flex(d["due_date"])
            if existing and replace_existing:
                existing.total_amount = float(d["amount"])
                existing.due_date = due_d
                existing.applicability_type = app_type
                existing.is_optional = is_opt
                if d.get("fee_code"):
                    existing.fee_code = d["fee_code"]
                updated += 1
            elif not existing:
                db.add(FeeStructureDB(
                    school_id=school_id,
                    fee_code=d.get("fee_code") or None,
                    academic_year=d["academic_year"],
                    grade=d["grade"],
                    target_section=d.get("target_section") or "ALL",
                    fee_head=d["fee_head"],
                    applicability_type=app_type,
                    service_group_identifier=d.get("service_group_identifier") or None,
                    total_amount=float(d["amount"]),
                    installment_name=d["installment_name"],
                    due_date=due_d,
                    grace_period_days=int(float(d.get("grace_period_days") or 7)),
                    late_fine_per_day=float(d.get("late_fine_per_day") or 50),
                    is_optional=is_opt,
                    is_active=True,
                ))
                created += 1

        elif op == "submissions":
            st = students_by_adm.get(d["admission_no"].upper())
            if not st:
                rejected += 1
                continue
            amt = float(d["amount_paid"])
            pay_date = _parse_date_flex(d["payment_date"])
            head_f = (d.get("fee_head") or "").lower()
            inst_f = (d.get("installment_name") or "").lower()
            fs = next(
                (f for f in structs if f.grade == st.grade and (not head_f or head_f in f.fee_head.lower()) and (not inst_f or inst_f in f.installment_name.lower())),
                None,
            )
            rcp_no = generate_receipt_number(db, school_id, prefix=prefix)
            db.add(FeePaymentDB(
                school_id=school_id,
                student_id=st.id,
                fee_structure_id=fs.id if fs else None,
                academic_year=fs.academic_year if fs else "2026-27",
                receipt_no=rcp_no,
                base_amount_paid=round(amt, 2),
                fine_amount_paid=0.0,
                discount_waiver=0.0,
                total_paid=round(amt, 2),
                payment_mode=d["payment_mode"],
                transaction_ref=d.get("transaction_ref") or None,
                gateway_status="COMPLETED",
                payment_date=pay_date,
                collected_by=current_user.id,
                remarks=d.get("remarks") or "Bulk CSV import",
            ))
            db.flush()
            created += 1

        elif op == "assignments":
            st = students_by_adm.get(d["admission_no"].upper())
            fcode = d["fee_code"].upper()
            matched = [f for f in structs if f.academic_year == d["academic_year"] and f.grade in (st.grade, "ALL") and ((getattr(f, "fee_code", "") or "").upper() == fcode or str(f.id).upper() == fcode or f.fee_head.upper() == fcode)]
            if not st or not matched:
                rejected += 1
                continue
            for fs in matched:
                if d.get("remove_assignment") == "YES":
                    if not confirm_removals:
                        skipped += 1
                        continue
                    asg = db.query(StudentFeeAssignmentDB).filter(StudentFeeAssignmentDB.school_id == school_id, StudentFeeAssignmentDB.student_id == st.id, StudentFeeAssignmentDB.fee_structure_id == fs.id, StudentFeeAssignmentDB.is_active == True).first()
                    if asg:
                        asg.is_active = False
                        asg.discontinued_at = datetime.now(timezone.utc)
                        updated += 1
                    continue
                db.add(StudentFeeAssignmentDB(
                    school_id=school_id,
                    student_id=st.id,
                    fee_structure_id=fs.id,
                    academic_year=fs.academic_year,
                    assignment_type=getattr(fs, "applicability_type", None) or "OPTIONAL_SERVICE",
                    service_group_identifier=d.get("service_group_identifier") or getattr(fs, "service_group_identifier", None),
                    custom_amount=float(d["custom_amount"]) if str(d.get("custom_amount") or "").strip() else None,
                    effective_start_date=d.get("effective_start_date") or None,
                    effective_end_date=d.get("effective_end_date") or None,
                    proration_factor=float(d.get("proration_factor") or 1.0),
                    is_active=True,
                    assigned_by=current_user.id,
                ))
                created += 1

        elif op == "discounts":
            st = students_by_adm.get(d["admission_no"].upper())
            fcode = (d.get("fee_code") or "").upper()
            fs = next((f for f in structs if (getattr(f, "fee_code", "") or "").upper() == fcode or str(f.id).upper() == fcode), None) if fcode else None
            db.add(StudentConcessionDB(
                school_id=school_id,
                student_id=st.id,
                fee_structure_id=fs.id if fs else None,
                academic_year=d["academic_year"],
                concession_type=d["concession_type"],
                calculation_mode=d["calculation_mode"],
                value=float(d["value"]),
                reason=d["reason"],
                approved_by=d["approved_by"],
                approved_by_user_id=current_user.id,
                effective_date=d["effective_date"],
                is_active=True,
            ))
            created += 1

    log_fee_audit(db, school_id, current_user, f"fee.csv_commit.{op}", op, None, {"created": created, "updated": updated, "skipped": skipped, "rejected": rejected})
    db.commit()
    return {
        "status": "ok",
        "operation": op,
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "rejected": rejected,
        "errors": commit_errors,
        "error_csv": _build_error_csv(commit_errors) if commit_errors else "",
        "message": f"Import complete: {created} created, {updated} updated, {skipped} skipped, {rejected} rejected.",
    }
