"""
Centralized Fee Ledger Calculation Service.
Single source of truth for:
- Academic year resolution (with session isolation)
- Installment base fee, late fine, waiver, and status calculation
- Student fee ledger summary & breakdown
- School-wide financial overview totals (reconciled with student ledgers)
"""
from __future__ import annotations
from datetime import date, timedelta
from typing import Optional, List, Dict, Any
from sqlalchemy.orm import Session
from sqlalchemy import func

from models.school import SchoolDB
from models.student_db import StudentDB
from models.fee_structure_db import FeeStructureDB
from models.fee_payment_db import FeePaymentDB
from models.student_fee_assignment_db import StudentFeeAssignmentDB
from models.student_concession_db import StudentConcessionDB


def resolve_effective_academic_year(
    db: Session,
    school_id: str,
    requested_year: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Resolve the active academic year for fee operations.
    Prefers explicit requested_year; otherwise uses the latest academic_year
    with active FeeStructureDB records, falling back to SchoolDB.academic_year.
    """
    struct_years_rows = (
        db.query(FeeStructureDB.academic_year)
        .filter(FeeStructureDB.school_id == school_id, FeeStructureDB.is_active == True)
        .distinct()
        .all()
    )
    available_years = sorted(
        {str(r[0]).strip() for r in struct_years_rows if r and r[0]},
        reverse=True,
    )

    school = db.query(SchoolDB).filter(SchoolDB.id == school_id).first()
    school_year = (school.academic_year if school and school.academic_year else "2025-26").strip()
    if school_year and school_year not in available_years:
        available_years.append(school_year)
        available_years = sorted(set(available_years), reverse=True)

    req = (requested_year or "").strip()
    if req and req.upper() != "ALL":
        effective = req
    elif struct_years_rows:
        # Use latest academic year that has active fee structures (e.g. 2026-27)
        effective = sorted({str(r[0]).strip() for r in struct_years_rows if r and r[0]}, reverse=True)[0]
    else:
        effective = school_year

    return {
        "effective_academic_year": effective,
        "school_configured_year": school_year,
        "available_academic_years": available_years,
    }


def compute_installment_ledger(
    structure: FeeStructureDB,
    payments: List[FeePaymentDB],
    as_of_date: Optional[date] = None,
    effective_base_override: Optional[float] = None,
    concession_amount: float = 0.0,
    assignment: Optional[StudentFeeAssignmentDB] = None,
) -> Dict[str, Any]:
    """Compute authoritative balances, late fines, waivers, and status for one installment."""
    today = as_of_date or date.today()
    original_base = float(structure.total_amount or 0.0)
    base_amount = float(effective_base_override) if effective_base_override is not None else original_base

    base_paid = sum(float(p.base_amount_paid or 0.0) for p in payments)
    payment_base_waiver = sum(float(p.discount_waiver or 0.0) for p in payments)
    base_waiver = round(payment_base_waiver + float(concession_amount or 0.0), 2)
    fine_paid = sum(float(p.fine_amount_paid or 0.0) for p in payments)
    fine_waived = sum(float(getattr(p, "fine_waiver", 0.0) or 0.0) for p in payments)

    base_settled = base_paid + base_waiver
    base_balance = max(0.0, round(base_amount - base_settled, 2))

    grace_days = int(structure.grace_period_days or 0)
    fine_per_day = float(structure.late_fine_per_day or 0.0)
    max_fine = getattr(structure, "max_fine", None)
    grace_end_date = structure.due_date + timedelta(days=grace_days)

    historical_fine_accrued = 0.0
    accrued_fine = 0.0
    fine_due = 0.0
    days_overdue = 0

    if base_balance > 0:
        if today > grace_end_date and fine_per_day > 0:
            days_overdue = (today - grace_end_date).days
            raw_fine = days_overdue * fine_per_day
            if max_fine is not None:
                raw_fine = min(raw_fine, float(max_fine))
            accrued_fine = round(raw_fine, 2)
        fine_due = max(0.0, round(accrued_fine - fine_paid - fine_waived, 2))
    else:
        # Base settled: preserve historical fine calculation up to settlement date
        payment_dates = [p.payment_date for p in payments if p.payment_date]
        settled_date = max(payment_dates) if payment_dates else None
        if settled_date and settled_date > grace_end_date:
            days_overdue = (settled_date - grace_end_date).days
            raw_hist = days_overdue * fine_per_day
            if max_fine is not None:
                raw_hist = min(raw_hist, float(max_fine))
            historical_fine_accrued = round(raw_hist, 2)
        accrued_fine = historical_fine_accrued
        fine_due = 0.0

    unsettled_historical_fine = max(0.0, round(historical_fine_accrued - fine_paid - fine_waived, 2))

    if base_balance <= 0:
        status = "WAIVED" if (base_waiver > 0 and base_paid <= 0) else "PAID"
    elif today > grace_end_date:
        status = "OVERDUE"
    elif base_settled > 0:
        status = "PARTIALLY_PAID"
    elif today >= structure.due_date:
        status = "DUE"
    else:
        status = "UPCOMING"

    net_due = round(base_balance + fine_due, 2)
    is_currently_payable = status in ("OVERDUE", "DUE", "PARTIALLY_PAID")
    raw_app = (getattr(structure, "applicability_type", None) or "").strip().upper()
    if structure.is_optional and raw_app in ("", "MANDATORY"):
        applicability = "OPTIONAL_SERVICE"
    else:
        applicability = raw_app or ("OPTIONAL_SERVICE" if structure.is_optional else "MANDATORY")

    return {
        "structure_id": str(structure.id),
        "fee_code": getattr(structure, "fee_code", None) or "",
        "academic_year": structure.academic_year,
        "fee_head": structure.fee_head,
        "installment_name": structure.installment_name,
        "applicability_type": applicability,
        "service_group_identifier": (assignment.service_group_identifier if assignment and assignment.service_group_identifier else getattr(structure, "service_group_identifier", None)) or "",
        "billing_frequency": getattr(structure, "billing_frequency", None) or "QUARTERLY",
        "original_base_amount": round(original_base, 2),
        "base_amount": round(base_amount, 2),
        "amount_paid": round(base_paid, 2),
        "concession_amount": round(concession_amount or 0.0, 2),
        "base_waiver": round(base_waiver, 2),
        "base_balance": round(base_balance, 2),
        "balance": round(net_due, 2),  # Authoritative payable balance alias
        "late_fine": round(fine_due, 2),
        "accrued_fine": round(accrued_fine, 2),
        "fine_paid": round(fine_paid, 2),
        "fine_waived": round(fine_waived, 2),
        "historical_fine_accrued": round(historical_fine_accrued, 2),
        "unsettled_historical_fine": round(unsettled_historical_fine, 2),
        "net_due": round(net_due, 2),
        "due_date": str(structure.due_date),
        "grace_period_days": grace_days,
        "late_fine_per_day": fine_per_day,
        "max_fine": float(max_fine) if max_fine is not None else None,
        "days_overdue": days_overdue,
        "status": status,
        "is_currently_payable": is_currently_payable,
        "is_eligible_for_payment": base_balance > 0,
        "assignment_id": str(assignment.id) if assignment else None,
        "effective_start_date": assignment.effective_start_date if assignment else None,
        "effective_end_date": assignment.effective_end_date if assignment else None,
    }


def compute_student_fee_ledger(
    db: Session,
    school_id: str,
    student: StudentDB,
    academic_year: Optional[str] = None,
    as_of_date: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Centralized student fee ledger calculation scoped to one academic year.
    """
    year_info = resolve_effective_academic_year(db, str(school_id), academic_year)
    target_year = year_info["effective_academic_year"]

    structures = (
        db.query(FeeStructureDB)
        .filter(
            FeeStructureDB.school_id == school_id,
            FeeStructureDB.academic_year == target_year,
            FeeStructureDB.is_active == True,
        )
        .order_by(FeeStructureDB.due_date.asc())
        .all()
    )
    st_grade = (student.grade or "").strip().upper()
    st_section = (student.section or "").strip().upper()
    candidate_structures = []
    for s in structures:
        s_grade = (s.grade or "").strip().upper()
        if s_grade not in (st_grade, "ALL"):
            continue
        t_sec = (getattr(s, "target_section", None) or "ALL").strip().upper()
        if t_sec not in ("ALL", "", st_section):
            continue
        candidate_structures.append(s)

    assignments = (
        db.query(StudentFeeAssignmentDB)
        .filter(
            StudentFeeAssignmentDB.student_id == student.id,
            StudentFeeAssignmentDB.school_id == school_id,
            StudentFeeAssignmentDB.academic_year == target_year,
        )
        .all()
    )
    assign_by_struct = {str(a.fee_structure_id): a for a in assignments}

    concessions = (
        db.query(StudentConcessionDB)
        .filter(
            StudentConcessionDB.student_id == student.id,
            StudentConcessionDB.school_id == school_id,
            StudentConcessionDB.academic_year == target_year,
            StudentConcessionDB.is_active == True,
        )
        .all()
    )

    struct_ids = {str(s.id) for s in candidate_structures} | {str(a.fee_structure_id) for a in assignments}
    payments = (
        db.query(FeePaymentDB)
        .filter(
            FeePaymentDB.student_id == student.id,
            FeePaymentDB.school_id == school_id,
            FeePaymentDB.gateway_status == "COMPLETED",
        )
        .order_by(FeePaymentDB.payment_date.desc())
        .all()
    )

    payments_by_struct: Dict[str, List[FeePaymentDB]] = {}
    ad_hoc_base_paid = 0.0
    ad_hoc_fine_paid = 0.0
    ad_hoc_waivers = 0.0
    session_payments: List[FeePaymentDB] = []

    for p in payments:
        p_year = (getattr(p, "academic_year", None) or "").strip()
        if p.fee_structure_id and str(p.fee_structure_id) in struct_ids:
            payments_by_struct.setdefault(str(p.fee_structure_id), []).append(p)
            session_payments.append(p)
        elif not p.fee_structure_id and (not p_year or p_year == target_year):
            ad_hoc_base_paid += float(p.base_amount_paid or 0.0)
            ad_hoc_fine_paid += float(p.fine_amount_paid or 0.0)
            ad_hoc_waivers += float(p.discount_waiver or 0.0) + float(getattr(p, "fine_waiver", 0.0) or 0.0)
            session_payments.append(p)

    applicable_structures: List[FeeStructureDB] = []
    for s in candidate_structures:
        sid = str(s.id)
        raw_app = (getattr(s, "applicability_type", None) or "").strip().upper()
        if s.is_optional and raw_app in ("", "MANDATORY"):
            applicability = "OPTIONAL_SERVICE"
        else:
            applicability = raw_app or ("OPTIONAL_SERVICE" if s.is_optional else "MANDATORY")
        asg = assign_by_struct.get(sid)
        has_payments = len(payments_by_struct.get(sid, [])) > 0

        if applicability == "MANDATORY":
            if asg and not asg.is_active and not has_payments:
                continue
            applicable_structures.append(s)
        else:
            if not asg and not has_payments:
                continue
            if asg and not asg.is_active and not has_payments:
                end_dt = None
                if asg.effective_end_date:
                    try:
                        end_dt = date.fromisoformat(str(asg.effective_end_date)[:10])
                    except ValueError:
                        end_dt = None
                elif asg.discontinued_at:
                    end_dt = asg.discontinued_at.date()
                if end_dt is None or (s.due_date and s.due_date > end_dt):
                    continue
            applicable_structures.append(s)

    effective_base_map: Dict[str, float] = {}
    for s in applicable_structures:
        sid = str(s.id)
        asg = assign_by_struct.get(sid)
        if asg and asg.custom_amount is not None:
            eff_base = float(asg.custom_amount)
        elif asg and asg.proration_factor is not None and float(asg.proration_factor) != 1.0:
            eff_base = round(float(s.total_amount or 0.0) * float(asg.proration_factor), 2)
        else:
            eff_base = float(s.total_amount or 0.0)
        effective_base_map[sid] = max(0.0, round(eff_base, 2))

    concession_by_struct: Dict[str, float] = {str(s.id): 0.0 for s in applicable_structures}
    general_concessions: List[StudentConcessionDB] = []
    for c in concessions:
        if c.fee_structure_id and str(c.fee_structure_id) in concession_by_struct:
            sid = str(c.fee_structure_id)
            eb = effective_base_map[sid]
            amt = round(eb * float(c.value) / 100.0, 2) if (c.calculation_mode or "").upper() == "PERCENTAGE" else float(c.value)
            concession_by_struct[sid] = min(eb, round(concession_by_struct[sid] + amt, 2))
        elif not c.fee_structure_id:
            general_concessions.append(c)

    for c in general_concessions:
        if (c.calculation_mode or "").upper() == "PERCENTAGE":
            for s in applicable_structures:
                sid = str(s.id)
                app_type = (getattr(s, "applicability_type", None) or ("OPTIONAL_SERVICE" if s.is_optional else "MANDATORY")).upper()
                if app_type == "MANDATORY":
                    eb = effective_base_map[sid]
                    amt = round(eb * float(c.value) / 100.0, 2)
                    concession_by_struct[sid] = min(eb, round(concession_by_struct[sid] + amt, 2))
        else:
            remaining_c = float(c.value)
            for s in applicable_structures:
                if remaining_c <= 0:
                    break
                sid = str(s.id)
                eb = effective_base_map[sid]
                headroom = max(0.0, eb - concession_by_struct[sid])
                take = min(headroom, remaining_c)
                concession_by_struct[sid] = round(concession_by_struct[sid] + take, 2)
                remaining_c = round(remaining_c - take, 2)

    breakdown = []
    total_assigned_base = 0.0
    total_assigned_academic_fees = 0.0
    additional_optional_fees = 0.0
    approved_concessions_total = 0.0
    base_fees_paid = 0.0
    remaining_base_fees = 0.0
    accrued_fines_unpaid = 0.0
    fines_paid = 0.0
    base_waivers = 0.0
    fine_waivers = 0.0
    historical_fines_accrued = 0.0
    unsettled_historical_fines = 0.0
    currently_payable = 0.0
    future_installments = 0.0

    for s in applicable_structures:
        sid = str(s.id)
        item = compute_installment_ledger(
            s,
            payments_by_struct.get(sid, []),
            as_of_date=as_of_date,
            effective_base_override=effective_base_map[sid],
            concession_amount=concession_by_struct.get(sid, 0.0),
            assignment=assign_by_struct.get(sid),
        )
        breakdown.append(item)
        total_assigned_base += item["base_amount"]
        if item["applicability_type"] == "MANDATORY":
            total_assigned_academic_fees += item["base_amount"]
        else:
            additional_optional_fees += item["base_amount"]
        approved_concessions_total += item["concession_amount"]
        base_fees_paid += item["amount_paid"]
        remaining_base_fees += item["base_balance"]
        if item["base_balance"] > 0:
            accrued_fines_unpaid += item["late_fine"]
        fines_paid += item["fine_paid"]
        base_waivers += item["base_waiver"]
        fine_waivers += item["fine_waived"]
        historical_fines_accrued += item["historical_fine_accrued"]
        unsettled_historical_fines += item["unsettled_historical_fine"]
        if item["is_currently_payable"]:
            currently_payable += item["net_due"]
        elif item["status"] == "UPCOMING":
            future_installments += item["net_due"]

    base_fees_paid += ad_hoc_base_paid
    fines_paid += ad_hoc_fine_paid
    remaining_base_fees = max(0.0, round(remaining_base_fees - ad_hoc_base_paid - ad_hoc_waivers, 2))
    currently_payable = max(0.0, round(currently_payable - ad_hoc_base_paid - ad_hoc_waivers, 2))

    total_paid = round(base_fees_paid + fines_paid, 2)
    approved_waivers = round(base_waivers + fine_waivers + ad_hoc_waivers, 2)
    total_outstanding = round(remaining_base_fees + accrued_fines_unpaid, 2)

    has_overdue = any(i["status"] == "OVERDUE" for i in breakdown)
    overall_status = "CLEAR" if total_outstanding <= 0 else ("OVERDUE" if has_overdue else "PENDING")

    return {
        "academic_year": target_year,
        "available_academic_years": year_info["available_academic_years"],
        "summary": {
            "academic_year": target_year,
            "total_assigned_academic_fees": round(total_assigned_academic_fees, 2),
            "additional_optional_fees": round(additional_optional_fees, 2),
            "total_assigned_base_fees": round(total_assigned_base, 2),
            "total_fee_expected": round(total_assigned_base, 2),
            "base_fees_paid": round(base_fees_paid, 2),
            "remaining_base_fees": round(remaining_base_fees, 2),
            "accrued_fines": round(accrued_fines_unpaid, 2),
            "fines_paid": round(fines_paid, 2),
            "approved_concessions": round(approved_concessions_total, 2),
            "approved_waivers": round(approved_waivers, 2),
            "base_waivers": round(base_waivers, 2),
            "fine_waivers": round(fine_waivers, 2),
            "historical_fines_accrued": round(historical_fines_accrued, 2),
            "unsettled_historical_fines": round(unsettled_historical_fines, 2),
            "total_fee_paid": round(total_paid, 2),
            "currently_payable_amount": round(currently_payable, 2),
            "future_installments_amount": round(future_installments, 2),
            "total_balance_outstanding": round(total_outstanding, 2),
            "total_outstanding": round(total_outstanding, 2),
            "status": overall_status,
        },
        "breakdown": breakdown,
        "session_payments": session_payments,
    }


def compute_school_fee_overview(
    db: Session,
    school_id: str,
    academic_year: Optional[str] = None,
    grade: Optional[str] = None,
    section: Optional[str] = None,
    fee_head: Optional[str] = None,
    student_id: Optional[str] = None,
    as_of_date: Optional[date] = None,
) -> Dict[str, Any]:
    """
    Reconciled school-wide financial overview computed directly from individual student ledgers.
    """
    year_info = resolve_effective_academic_year(db, str(school_id), academic_year)
    target_year = year_info["effective_academic_year"]

    st_q = db.query(StudentDB).filter(StudentDB.school_id == school_id, StudentDB.is_active == True)
    if student_id and student_id.upper() != "ALL":
        st_q = st_q.filter(StudentDB.id == student_id)
    if grade and grade.upper() != "ALL":
        st_q = st_q.filter(func.upper(func.trim(StudentDB.grade)) == grade.strip().upper())
    if section and section.upper() != "ALL":
        st_q = st_q.filter(func.upper(func.trim(StudentDB.section)) == section.strip().upper())
    students = st_q.all()

    expected_base_fees = 0.0
    assigned_academic_fees = 0.0
    additional_optional_fees = 0.0
    base_fees_collected = 0.0
    outstanding_base_fees = 0.0
    accrued_late_fines = 0.0
    late_fines_collected = 0.0
    approved_concessions = 0.0
    approved_waivers = 0.0
    net_outstanding_payable = 0.0
    currently_payable_amount = 0.0
    future_installments = 0.0

    head_filter = (fee_head or "").strip()
    filter_by_head = bool(head_filter and head_filter.upper() != "ALL")

    for st in students:
        ledger = compute_student_fee_ledger(db, school_id, st, academic_year=target_year, as_of_date=as_of_date)
        if not filter_by_head:
            s = ledger["summary"]
            expected_base_fees += s["total_assigned_base_fees"]
            assigned_academic_fees += s["total_assigned_academic_fees"]
            additional_optional_fees += s["additional_optional_fees"]
            base_fees_collected += s["base_fees_paid"]
            outstanding_base_fees += s["remaining_base_fees"]
            accrued_late_fines += s["accrued_fines"]
            late_fines_collected += s["fines_paid"]
            approved_concessions += s["approved_concessions"]
            approved_waivers += s["approved_waivers"]
            net_outstanding_payable += s["total_balance_outstanding"]
            currently_payable_amount += s["currently_payable_amount"]
            future_installments += s["future_installments_amount"]
        else:
            for item in ledger["breakdown"]:
                if item["fee_head"] != head_filter:
                    continue
                expected_base_fees += item["base_amount"]
                if item["applicability_type"] == "MANDATORY":
                    assigned_academic_fees += item["base_amount"]
                else:
                    additional_optional_fees += item["base_amount"]
                base_fees_collected += item["amount_paid"]
                outstanding_base_fees += item["base_balance"]
                if item["base_balance"] > 0:
                    accrued_late_fines += item["late_fine"]
                late_fines_collected += item["fine_paid"]
                approved_concessions += item["concession_amount"]
                approved_waivers += item["base_waiver"] + item["fine_waived"]
                net_outstanding_payable += item["net_due"]
                if item["is_currently_payable"]:
                    currently_payable_amount += item["net_due"]
                elif item["status"] == "UPCOMING":
                    future_installments += item["net_due"]

    total_collected = round(base_fees_collected + late_fines_collected, 2)
    return {
        "academic_year": target_year,
        "school_configured_year": year_info["school_configured_year"],
        "available_academic_years": year_info["available_academic_years"],
        "expected_base_fees": round(expected_base_fees, 2),
        "assigned_academic_fees": round(assigned_academic_fees, 2),
        "additional_optional_fees": round(additional_optional_fees, 2),
        "total_base_collected": round(base_fees_collected, 2),
        "outstanding_base_fees": round(outstanding_base_fees, 2),
        "accrued_late_fines": round(accrued_late_fines, 2),
        "late_fines_collected": round(late_fines_collected, 2),
        "approved_concessions": round(approved_concessions, 2),
        "approved_waivers": round(approved_waivers, 2),
        "currently_payable_amount": round(currently_payable_amount, 2),
        "net_outstanding_payable": round(net_outstanding_payable, 2),
        "future_installments": round(future_installments, 2),
        # Backward-compatible aliases
        "total_collected": total_collected,
        "total_expected": round(expected_base_fees, 2),
        "total_outstanding": round(net_outstanding_payable, 2),
    }
