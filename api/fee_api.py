"""
Fee Management API — Multi-Tenant School Gateway Configuration, Ledger Calculation,
Offline Counter Collection, Online Parent Payment, and Receipt Generation.
SECURED: All endpoints require auth; school_id is extracted from the JWT user context.
"""
from __future__ import annotations
from datetime import date, datetime, timezone
import hashlib
import hmac
import json
import base64
import csv
import io
import zipfile
import xml.etree.ElementTree as ET
import urllib.request
import urllib.error
from typing import Optional, List, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, Query, Response, UploadFile, File, Form
from sqlalchemy.orm import Session
from sqlalchemy import func, desc

from services.pdf_service import generate_html_fee_receipt
from services.fee_ledger_service import (
    compute_student_fee_ledger,
    compute_school_fee_overview,
    resolve_effective_academic_year,
)

from db.session import get_db
from models.school import SchoolDB
from models.student_db import StudentDB
from models.user_db import UserDB
from models.school_payment_config_db import SchoolPaymentConfigDB
from models.fee_structure_db import FeeStructureDB
from models.fee_payment_db import FeePaymentDB
from models.parent_student_db import ParentStudentDB
from core.config import settings
from core.security import encrypt_credential, decrypt_credential
from auth.dependencies import get_current_user, get_current_user_optional, require_role, require_school_match
from auth.plan_guard import require_feature

router = APIRouter(
    prefix="/fees",
    tags=["Fee Management"],
    dependencies=[Depends(require_feature("fee_management"))],
)


def _get_effective_school_id(user: UserDB, school_id_override: Optional[str] = None) -> str:
    if school_id_override and ((user.role or "").strip() == "SuperAdmin" or (user.role or "").strip().lower() in ["parent", "student"]):
        return school_id_override
    if user.school_id:
        return str(user.school_id)
    if school_id_override:
        return school_id_override
    raise HTTPException(status_code=403, detail="User is not assigned to any school")


def generate_receipt_number(db: Session, school_id: str, prefix: str = "RCP") -> str:
    """Generates globally unique receipt number e.g. RCP-2026-00042-A1B2"""
    import secrets
    current_year = date.today().year
    count = db.query(func.count(FeePaymentDB.id)).filter(
        FeePaymentDB.school_id == school_id
    ).scalar() or 0
    seq = count + 1
    while True:
        suffix = secrets.token_hex(2).upper()
        candidate = f"{prefix}-{current_year}-{seq:05d}-{suffix}"
        exists = db.query(FeePaymentDB.id).filter(FeePaymentDB.receipt_no == candidate).first()
        if not exists:
            return candidate
        seq += 1


# ── School Gateway & UPI Settings ─────────────────────────────
@router.get("/config")
def get_payment_config(
    school_id: Optional[str] = None,
    current_user: UserDB = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    target_school_id = _get_effective_school_id(current_user, school_id)
    config = db.query(SchoolPaymentConfigDB).filter(SchoolPaymentConfigDB.school_id == target_school_id).first()
    if not config:
        return {
            "school_id": target_school_id,
            "gateway_provider": "MANUAL",
            "merchant_key": "",
            "merchant_secret_masked": "",
            "has_secret": False,
            "upi_vpa": "school@upi",
            "upi_account_name": "School Administration",
            "bank_name": "",
            "bank_account_no": "",
            "bank_ifsc": "",
            "bank_account_holder": "",
            "qr_code_url": "",
            "payment_instructions": "",
            "receipt_prefix": "RCP",
            "is_active": True
        }
    return {
        "id": str(config.id),
        "school_id": str(config.school_id),
        "gateway_provider": config.gateway_provider,
        "merchant_key": config.merchant_key or "",
        "merchant_secret_masked": "••••••••••••••••" if config.merchant_secret else "",
        "has_secret": bool(config.merchant_secret),
        "upi_vpa": config.upi_vpa or "",
        "upi_account_name": config.upi_account_name or "",
        "bank_name": getattr(config, "bank_name", "") or "",
        "bank_account_no": getattr(config, "bank_account_no", "") or "",
        "bank_ifsc": getattr(config, "bank_ifsc", "") or "",
        "bank_account_holder": getattr(config, "bank_account_holder", "") or "",
        "qr_code_url": getattr(config, "qr_code_url", "") or "",
        "payment_instructions": getattr(config, "payment_instructions", "") or "",
        "receipt_prefix": config.receipt_prefix or "RCP",
        "receipt_template_url": getattr(config, "receipt_template_url", "") or "",
        "receipt_template_html": getattr(config, "receipt_template_html", "") or "",
        "is_active": config.is_active
    }


@router.post("/config")
def save_payment_config(
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db)
):
    target_school_id = _get_effective_school_id(current_user, payload.get("school_id"))

    config = db.query(SchoolPaymentConfigDB).filter(SchoolPaymentConfigDB.school_id == target_school_id).first()
    if not config:
        config = SchoolPaymentConfigDB(school_id=target_school_id)
        db.add(config)

    config.gateway_provider = payload.get("gateway_provider", "MANUAL")
    config.merchant_key = payload.get("merchant_key")

    # Secure AES-256 encryption: only update if a new secret was provided (not masked)
    raw_secret = payload.get("merchant_secret")
    if raw_secret and not raw_secret.startswith("••"):
        config.merchant_secret = encrypt_credential(raw_secret)

    config.upi_vpa = payload.get("upi_vpa")
    config.upi_account_name = payload.get("upi_account_name")
    if "bank_name" in payload:
        config.bank_name = payload.get("bank_name")
    if "bank_account_no" in payload:
        config.bank_account_no = payload.get("bank_account_no")
    if "bank_ifsc" in payload:
        config.bank_ifsc = payload.get("bank_ifsc")
    if "bank_account_holder" in payload:
        config.bank_account_holder = payload.get("bank_account_holder")
    if "qr_code_url" in payload:
        config.qr_code_url = payload.get("qr_code_url")
    if "receipt_template_url" in payload:
        config.receipt_template_url = payload.get("receipt_template_url")
    if "receipt_template_html" in payload:
        config.receipt_template_html = payload.get("receipt_template_html")
    config.receipt_prefix = (payload.get("receipt_prefix") or "RCP").strip().upper()
    config.is_active = payload.get("is_active", True)

    db.commit()
    db.refresh(config)
    return {
        "status": "ok",
        "message": "Payment settings and school banking credentials saved successfully",
        "has_secret": bool(config.merchant_secret)
    }


@router.post("/config/test")
def test_payment_gateway_connection(
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db)
):
    """
    Live real-time credential verification with payment gateway (Razorpay / Stripe / UPI).
    Performs real API handshake without saving.
    """
    target_school_id = _get_effective_school_id(current_user, payload.get("school_id"))
    provider = (payload.get("gateway_provider") or "MANUAL").upper()
    merchant_key = (payload.get("merchant_key") or "").strip()
    raw_secret = (payload.get("merchant_secret") or "").strip()

    # If secret is masked or missing, try loading stored decrypted secret from DB
    if (not raw_secret or raw_secret.startswith("••")) and target_school_id:
        config = db.query(SchoolPaymentConfigDB).filter(SchoolPaymentConfigDB.school_id == target_school_id).first()
        if config and config.merchant_secret:
            raw_secret = decrypt_credential(config.merchant_secret) or ""
        if not merchant_key and config and config.merchant_key:
            merchant_key = config.merchant_key

    if provider == "RAZORPAY":
        if not merchant_key or not raw_secret:
            raise HTTPException(status_code=400, detail="Both Razorpay Key ID and Key Secret are required to test connection.")
        try:
            auth_bytes = f"{merchant_key}:{raw_secret}".encode("utf-8")
            b64_auth = base64.b64encode(auth_bytes).decode("utf-8")
            req = urllib.request.Request(
                "https://api.razorpay.com/v1/payments?count=1",
                headers={
                    "Authorization": f"Basic {b64_auth}",
                    "User-Agent": "TechnulaEduFlow/2.0"
                }
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status == 200:
                    return {
                        "status": "success",
                        "valid": True,
                        "provider": "RAZORPAY",
                        "message": "Successfully authenticated with Razorpay Gateway! Live merchant API credentials verified."
                    }
        except urllib.error.HTTPError as e:
            if e.code == 401:
                return {
                    "status": "error",
                    "valid": False,
                    "provider": "RAZORPAY",
                    "message": "Razorpay Authentication Failed (HTTP 401): Invalid Key ID or Key Secret."
                }
            return {
                "status": "error",
                "valid": False,
                "provider": "RAZORPAY",
                "message": f"Razorpay API responded with status {e.code}."
            }
        except Exception as e:
            return {
                "status": "error",
                "valid": False,
                "provider": "RAZORPAY",
                "message": f"Connection error testing Razorpay: {str(e)}"
            }

    elif provider == "STRIPE":
        if not raw_secret:
            raise HTTPException(status_code=400, detail="Stripe Secret Key (sk_live_... or sk_test_...) is required.")
        try:
            req = urllib.request.Request(
                "https://api.stripe.com/v1/balance",
                headers={
                    "Authorization": f"Bearer {raw_secret}",
                    "User-Agent": "TechnulaEduFlow/2.0"
                }
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status == 200:
                    return {
                        "status": "success",
                        "valid": True,
                        "provider": "STRIPE",
                        "message": "Successfully authenticated with Stripe Checkout! API Secret Key verified."
                    }
        except urllib.error.HTTPError as e:
            return {
                "status": "error",
                "valid": False,
                "provider": "STRIPE",
                "message": f"Stripe API authentication failed (HTTP {e.code}). Please check your Secret Key."
            }
        except Exception as e:
            return {
                "status": "error",
                "valid": False,
                "provider": "STRIPE",
                "message": f"Connection error testing Stripe: {str(e)}"
            }

    elif provider in ["UPI", "MANUAL"]:
        upi_vpa = (payload.get("upi_vpa") or "").strip()
        if "@" not in upi_vpa:
            return {
                "status": "warning",
                "valid": True,
                "provider": provider,
                "message": "Offline Counter / Manual Cash collection active. UPI VPA not set or missing '@'."
            }
        return {
            "status": "success",
            "valid": True,
            "provider": provider,
            "message": f"UPI Direct Collection active with VPA: {upi_vpa}"
        }

    return {
        "status": "success",
        "valid": True,
        "provider": provider,
        "message": f"Gateway provider '{provider}' configured."
    }


# ── Fee Structure Management ──────────────────────────────────
@router.get("/structures")
def list_fee_structures(
    grade: Optional[str] = None,
    academic_year: Optional[str] = None,
    search: Optional[str] = None,
    page: Optional[int] = None,
    limit: Optional[int] = None,
    current_user: UserDB = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    target_school_id = _get_effective_school_id(current_user)
    query = db.query(FeeStructureDB).filter(FeeStructureDB.school_id == target_school_id, FeeStructureDB.is_active == True)
    if grade:
        query = query.filter(FeeStructureDB.grade == grade)
    if academic_year:
        query = query.filter(FeeStructureDB.academic_year == academic_year)
    if search:
        s = f"%{search.strip()}%"
        query = query.filter(FeeStructureDB.fee_head.ilike(s) | FeeStructureDB.installment_name.ilike(s))

    total = query.count()
    if page is not None:
        eff_page = max(1, page)
        eff_limit = max(1, limit or 20)
        offset = (eff_page - 1) * eff_limit
        rows = query.order_by(FeeStructureDB.grade.asc(), FeeStructureDB.due_date.asc()).offset(offset).limit(eff_limit).all()
    else:
        rows = query.order_by(FeeStructureDB.grade.asc(), FeeStructureDB.due_date.asc()).all()

    items = [
        {
            "id": str(f.id),
            "fee_code": getattr(f, "fee_code", None) or "",
            "academic_year": f.academic_year,
            "grade": f.grade,
            "target_section": getattr(f, "target_section", None) or "ALL",
            "fee_head": f.fee_head,
            "applicability_type": (getattr(f, "applicability_type", None) or ("OPTIONAL_SERVICE" if f.is_optional else "MANDATORY")).upper(),
            "service_group_identifier": getattr(f, "service_group_identifier", None) or "",
            "billing_frequency": getattr(f, "billing_frequency", None) or "QUARTERLY",
            "total_amount": f.total_amount,
            "installment_name": f.installment_name,
            "due_date": str(f.due_date),
            "grace_period_days": f.grace_period_days,
            "late_fine_per_day": f.late_fine_per_day,
            "max_fine": getattr(f, "max_fine", None),
            "clear_fine_on_base_pay": bool(getattr(f, "clear_fine_on_base_pay", False)),
            "is_optional": f.is_optional,
        }
        for f in rows
    ]

    if page is not None:
        eff_limit = limit or 20
        return {
            "items": items,
            "total": total,
            "page": page,
            "limit": eff_limit,
            "total_pages": (total + eff_limit - 1) // eff_limit,
        }

    return items


@router.post("/structures")
def create_fee_structure(
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db)
):
    target_school_id = _get_effective_school_id(current_user)
    grade = payload.get("grade")
    fee_head = payload.get("fee_head")
    total_amount = float(payload.get("total_amount", 0.0))
    installment_name = payload.get("installment_name", "Term 1")
    due_date_str = payload.get("due_date")

    if not grade or not fee_head or total_amount <= 0 or not due_date_str:
        raise HTTPException(status_code=400, detail="grade, fee_head, amount, and due_date are required")

    due_d = datetime.strptime(due_date_str, "%Y-%m-%d").date()
    app_type = (payload.get("applicability_type") or ("OPTIONAL_SERVICE" if payload.get("is_optional") else "MANDATORY")).strip().upper()
    max_fine_val = payload.get("max_fine")

    structure = FeeStructureDB(
        school_id=target_school_id,
        fee_code=(payload.get("fee_code") or "").strip() or None,
        academic_year=payload.get("academic_year", "2026-27"),
        grade=grade,
        target_section=(payload.get("target_section") or "ALL").strip(),
        fee_head=fee_head,
        applicability_type=app_type,
        service_group_identifier=(payload.get("service_group_identifier") or "").strip() or None,
        billing_frequency=(payload.get("billing_frequency") or "QUARTERLY").strip().upper(),
        total_amount=total_amount,
        installment_name=installment_name,
        due_date=due_d,
        grace_period_days=int(payload.get("grace_period_days", 7)),
        late_fine_per_day=float(payload.get("late_fine_per_day", 50.0)),
        max_fine=float(max_fine_val) if max_fine_val not in (None, "") else None,
        clear_fine_on_base_pay=bool(payload.get("clear_fine_on_base_pay", False)),
        is_optional=(app_type != "MANDATORY"),
    )
    db.add(structure)
    db.commit()
    db.refresh(structure)
    return {"status": "ok", "id": str(structure.id), "message": "Fee structure created"}


@router.post("/structures/batch")
def create_fee_structures_batch(
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db)
):
    target_school_id = _get_effective_school_id(current_user)
    items = payload.get("items", [])
    if not items:
        raise HTTPException(status_code=400, detail="items list is required")

    created = []
    for item in items:
        grade = str(item.get("grade", "")).strip()
        fee_head = str(item.get("fee_head", "")).strip()
        total_amount = float(item.get("total_amount", 0.0))
        installment_name = str(item.get("installment_name", "Installment")).strip()
        due_date_str = item.get("due_date")

        if not grade or not fee_head or total_amount <= 0 or not due_date_str:
            continue

        try:
            due_d = datetime.strptime(due_date_str, "%Y-%m-%d").date()
        except Exception:
            continue

        app_type = (item.get("applicability_type") or ("OPTIONAL_SERVICE" if item.get("is_optional") else "MANDATORY")).strip().upper()
        max_fine_val = item.get("max_fine")
        structure = FeeStructureDB(
            school_id=target_school_id,
            fee_code=(item.get("fee_code") or "").strip() or None,
            academic_year=item.get("academic_year", "2026-27"),
            grade=grade,
            target_section=(item.get("target_section") or "ALL").strip(),
            fee_head=fee_head,
            applicability_type=app_type,
            service_group_identifier=(item.get("service_group_identifier") or "").strip() or None,
            billing_frequency=(item.get("billing_frequency") or "QUARTERLY").strip().upper(),
            total_amount=total_amount,
            installment_name=installment_name,
            due_date=due_d,
            grace_period_days=int(item.get("grace_period_days", 7)),
            late_fine_per_day=float(item.get("late_fine_per_day", 50.0)),
            max_fine=float(max_fine_val) if max_fine_val not in (None, "") else None,
            clear_fine_on_base_pay=bool(item.get("clear_fine_on_base_pay", False)),
            is_optional=(app_type != "MANDATORY"),
        )
        db.add(structure)
        created.append(structure)

    db.commit()
    return {
        "status": "ok",
        "created_count": len(created),
        "message": f"Successfully created {len(created)} fee schedule entries."
    }


def _parse_fee_due_date(val: Any) -> date:
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, date):
        return val
    raw = str(val or "").strip()
    # Handle Excel timestamp string like "2025-04-10 00:00:00"
    if " " in raw and len(raw) >= 10:
        raw_head = raw.split(" ")[0]
    else:
        raw_head = raw
    for candidate in (raw, raw_head):
        for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d"):
            try:
                return datetime.strptime(candidate, fmt).date()
            except ValueError:
                continue
    raise ValueError(f"Invalid date format '{raw}' (expected YYYY-MM-DD or DD-MM-YYYY)")


def _col_ref_to_idx(ref: str) -> int:
    col = 0
    for ch in ref:
        if ch.isalpha():
            col = col * 26 + (ord(ch.upper()) - ord("A") + 1)
        else:
            break
    return max(0, col - 1)


def _read_xlsx_rows_stdlib(raw_bytes: bytes) -> List[List[Any]]:
    """Zero-dependency .xlsx reader using zipfile + xml.etree.ElementTree."""
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        shared_strings: List[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            ss_root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in ss_root.iter():
                if si.tag.endswith("}si") or si.tag == "si":
                    parts = [t.text or "" for t in si.iter() if (t.tag.endswith("}t") or t.tag == "t")]
                    shared_strings.append("".join(parts))

        sheet_names = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
        if not sheet_names:
            return []
        ws_root = ET.fromstring(zf.read(sheet_names[0]))

        rows_out: List[List[Any]] = []
        for row_el in ws_root.iter():
            if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                continue
            row_cells: Dict[int, Any] = {}
            max_idx = -1
            for c_el in row_el:
                if not (c_el.tag.endswith("}c") or c_el.tag == "c"):
                    continue
                ref = c_el.attrib.get("r", "")
                idx = _col_ref_to_idx(ref) if ref else (max_idx + 1)
                max_idx = max(max_idx, idx)
                ctype = c_el.attrib.get("t", "")
                val: Any = ""
                if ctype == "inlineStr":
                    val = "".join(t.text or "" for t in c_el.iter() if (t.tag.endswith("}t") or t.tag == "t"))
                else:
                    v_el = next((ch for ch in c_el if ch.tag.endswith("}v") or ch.tag == "v"), None)
                    raw_v = v_el.text if v_el is not None and v_el.text is not None else ""
                    if ctype == "s" and raw_v != "":
                        ss_i = int(raw_v)
                        val = shared_strings[ss_i] if 0 <= ss_i < len(shared_strings) else ""
                    elif ctype == "b":
                        val = "true" if raw_v == "1" else "false"
                    else:
                        val = raw_v
                row_cells[idx] = val
            if max_idx >= 0:
                rows_out.append([row_cells.get(i, "") for i in range(max_idx + 1)])
        return rows_out


def _read_tabular_rows(raw_bytes: bytes, filename: str) -> List[Dict[str, str]]:
    """Parses CSV or Excel (.xlsx/.xls) bytes into a list of normalized {header_key: str_value} dicts."""
    fname = (filename or "").lower()
    rows: List[Dict[str, str]] = []
    if fname.endswith(".xlsx") or fname.endswith(".xls"):
        raw_rows: List[List[Any]] = []
        try:
            import openpyxl
            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True)
            ws = wb.active
            raw_rows = [list(r) for r in ws.iter_rows(values_only=True)]
        except ImportError:
            if fname.endswith(".xls") and not fname.endswith(".xlsx"):
                raise HTTPException(status_code=400, detail="Legacy .xls binary format requires openpyxl; please upload .xlsx or .csv")
            try:
                raw_rows = _read_xlsx_rows_stdlib(raw_bytes)
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"Unable to read Excel (.xlsx) file: {exc}")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Unable to read Excel file: {exc}")
        if not raw_rows:
            return []
        headers = [str(h or "").strip().lower().replace(" ", "_") for h in raw_rows[0]]
        for r in raw_rows[1:]:
            norm: Dict[str, str] = {}
            for idx, h in enumerate(headers):
                if not h:
                    continue
                val = r[idx] if idx < len(r) else ""
                if isinstance(val, datetime):
                    norm[h] = val.date().isoformat()
                elif isinstance(val, date):
                    norm[h] = val.isoformat()
                elif val is None:
                    norm[h] = ""
                else:
                    # Clean trailing .0 on numeric Excel cells like grade 10.0
                    sval = str(val).strip()
                    if isinstance(val, float) and val.is_integer():
                        sval = str(int(val))
                    norm[h] = sval
            if any(norm.values()):
                rows.append(norm)
        return rows

    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw_bytes.decode("latin-1")

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise HTTPException(status_code=400, detail="CSV file is missing a header row")
    for raw_row in reader:
        norm = {str(k).strip().lower().replace(" ", "_"): (str(v).strip() if v is not None else "") for k, v in raw_row.items() if k is not None}
        if any(norm.values()):
            rows.append(norm)
    return rows


def _expand_fee_grades(raw_grade: str) -> List[str]:
    g = (raw_grade or "").strip()
    if not g:
        return []
    low = g.lower()
    if low in ("all", "all_1_to_12", "1-12"):
        return [str(i) for i in range(1, 13)]
    if "," in g:
        return [part.strip() for part in g.split(",") if part.strip()]
    return [g]


@router.get("/structures/csv-template")
def download_fee_structures_csv_template(
    current_user: UserDB = Depends(require_role(["Admin"])),
):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "grade",
        "fee_head",
        "installment_name",
        "total_amount",
        "due_date",
        "grace_period_days",
        "late_fine_per_day",
        "is_optional",
        "academic_year",
    ])
    writer.writerow(["10", "Tuition Fee", "Quarter 1 (Apr-Jun)", "7500", "2025-04-10", "7", "50", "false", "2025-26"])
    writer.writerow(["10", "Tuition Fee", "Quarter 2 (Jul-Sep)", "7500", "2025-07-10", "7", "50", "false", "2025-26"])
    writer.writerow(["9,10", "Computer & IT Lab Fee", "Annual Lab Fee", "2400", "2025-05-15", "7", "25", "false", "2025-26"])
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="fee_structures_template.csv"'},
    )


@router.post("/structures/import-csv")
async def import_fee_structures_csv(
    file: UploadFile = File(...),
    academic_year: str = Form("2025-26"),
    replace_existing: bool = Form(False),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Bulk upload class-wise fee structures / installments from CSV or Excel (.xlsx/.xls)."""
    target_school_id = _get_effective_school_id(current_user)
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    parsed_rows = _read_tabular_rows(raw_bytes, getattr(file, "filename", "") or "upload.csv")
    if not parsed_rows:
        raise HTTPException(status_code=400, detail="No data rows found in the uploaded file")

    created_count = 0
    updated_count = 0
    errors: List[str] = []

    for row_idx, norm in enumerate(parsed_rows, start=2):
        raw_grade = norm.get("grade") or norm.get("class") or norm.get("class_name") or ""
        fee_head = norm.get("fee_head") or norm.get("head") or norm.get("fee_category") or norm.get("category") or ""
        installment_name = norm.get("installment_name") or norm.get("installment") or norm.get("term") or "Installment 1"
        amount_str = norm.get("total_amount") or norm.get("amount") or norm.get("fee_amount") or ""
        due_date_str = norm.get("due_date") or norm.get("due") or ""
        row_year = norm.get("academic_year") or academic_year or "2025-26"

        grades = _expand_fee_grades(raw_grade)
        if not grades or not fee_head or not amount_str or not due_date_str:
            errors.append(f"Row {row_idx}: missing required field (grade, fee_head, total_amount, or due_date)")
            continue

        try:
            total_amount = float(amount_str.replace(",", ""))
            if total_amount <= 0:
                raise ValueError("Amount must be > 0")
        except Exception:
            errors.append(f"Row {row_idx}: invalid amount '{amount_str}'")
            continue

        try:
            due_d = _parse_fee_due_date(due_date_str)
        except ValueError as ve:
            errors.append(f"Row {row_idx}: {ve}")
            continue

        try:
            grace_days = int(float(norm.get("grace_period_days") or norm.get("grace_days") or 7))
        except Exception:
            grace_days = 7

        try:
            late_fine = float(norm.get("late_fine_per_day") or norm.get("late_fine") or 50.0)
        except Exception:
            late_fine = 50.0

        opt_raw = (norm.get("is_optional") or norm.get("optional") or "false").lower()
        is_optional = opt_raw in ("1", "true", "yes", "y")

        for g in grades:
            existing = None
            if replace_existing:
                existing = db.query(FeeStructureDB).filter(
                    FeeStructureDB.school_id == target_school_id,
                    FeeStructureDB.academic_year == row_year,
                    FeeStructureDB.grade == g,
                    FeeStructureDB.fee_head == fee_head,
                    FeeStructureDB.installment_name == installment_name,
                ).first()

            if existing:
                existing.total_amount = total_amount
                existing.due_date = due_d
                existing.grace_period_days = grace_days
                existing.late_fine_per_day = late_fine
                existing.is_optional = is_optional
                updated_count += 1
            else:
                db.add(FeeStructureDB(
                    school_id=target_school_id,
                    academic_year=row_year,
                    grade=g,
                    fee_head=fee_head,
                    total_amount=total_amount,
                    installment_name=installment_name,
                    due_date=due_d,
                    grace_period_days=grace_days,
                    late_fine_per_day=late_fine,
                    is_optional=is_optional,
                ))
                created_count += 1

    db.commit()
    return {
        "status": "ok",
        "created_count": created_count,
        "updated_count": updated_count,
        "errors": errors[:25],
        "message": f"Imported {created_count} created, {updated_count} updated fee installments." + (f" ({len(errors)} skipped)" if errors else ""),
    }


@router.put("/structures/{structure_id}")
def update_fee_structure(
    structure_id: str,
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db)
):
    target_school_id = _get_effective_school_id(current_user)
    st = db.query(FeeStructureDB).filter(
        FeeStructureDB.id == structure_id,
        FeeStructureDB.school_id == target_school_id
    ).first()
    if not st:
        raise HTTPException(status_code=404, detail="Fee structure not found")

    if "fee_head" in payload and payload["fee_head"]:
        st.fee_head = payload["fee_head"].strip()
    if "amount" in payload:
        st.total_amount = float(payload["amount"])
    if "grade" in payload:
        st.grade = payload["grade"]
    if "due_date" in payload and payload["due_date"]:
        from datetime import datetime as dt
        st.due_date = dt.strptime(payload["due_date"], "%Y-%m-%d").date()
    if "installment_name" in payload:
        st.installment_name = payload["installment_name"]
    if "is_active" in payload:
        st.is_active = payload["is_active"]

    db.commit()
    return {"status": "ok", "message": f"Fee structure '{st.fee_head}' updated"}


@router.delete("/structures/{structure_id}")
def delete_fee_structure(
    structure_id: str,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db)
):
    target_school_id = _get_effective_school_id(current_user)
    st = db.query(FeeStructureDB).filter(
        FeeStructureDB.id == structure_id,
        FeeStructureDB.school_id == target_school_id
    ).first()
    if not st:
        raise HTTPException(status_code=404, detail="Fee structure not found")
    st.is_active = False
    db.commit()
    return {"status": "ok", "message": "Fee structure deactivated"}


# ── Student Fee Ledger & Dues Computation ─────────────────────
@router.get("/student/{student_id}/dues")
def get_student_fee_dues(
    student_id: str,
    academic_year: Optional[str] = None,
    current_user: UserDB = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Computes real itemized fee ledger for a student using centralized fee_ledger_service:
    - Verifies student belongs to authenticated user's school.
    - If parent, verifies approved, verified parent-student link.
    """
    student = db.query(StudentDB).filter(StudentDB.id == student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    target_school_id = student.school_id

    # Parent scoping check — must have an approved, verified link to this student
    if (current_user.role or "").strip().lower() in ["parent", "student"]:
        link = db.query(ParentStudentDB).filter(
            ParentStudentDB.parent_user_id == current_user.id,
            ParentStudentDB.student_id == student_id,
            ParentStudentDB.is_verified == True,
            ParentStudentDB.status == "approved",
        ).first()
        if not link:
            raise HTTPException(status_code=403, detail="Access denied: You are not authorized to view this student's fee records.")
    elif (current_user.role or "").strip() != "SuperAdmin":
        user_school_id = _get_effective_school_id(current_user)
        if str(student.school_id) != user_school_id:
            raise HTTPException(status_code=403, detail="Access denied: Student belongs to another school")

    ledger = compute_student_fee_ledger(db, str(target_school_id), student, academic_year=academic_year)

    # All payments for this student (completed + pending verification) for transparent history
    all_payments = db.query(FeePaymentDB).filter(
        FeePaymentDB.student_id == student_id,
        FeePaymentDB.school_id == target_school_id,
        FeePaymentDB.gateway_status.in_(["COMPLETED", "PENDING_VERIFICATION"]),
    ).order_by(FeePaymentDB.payment_date.desc()).all()

    payment_history = [
        {
            "id": str(p.id),
            "receipt_no": p.receipt_no,
            "total_paid": p.total_paid,
            "base_amount_paid": p.base_amount_paid,
            "fine_amount_paid": p.fine_amount_paid,
            "discount_waiver": p.discount_waiver,
            "fine_waiver": getattr(p, "fine_waiver", 0.0) or 0.0,
            "payment_mode": p.payment_mode,
            "transaction_ref": p.transaction_ref,
            "gateway_status": p.gateway_status,
            "payment_date": str(p.payment_date),
            "remarks": p.remarks,
        }
        for p in all_payments
    ]

    school_config = db.query(SchoolPaymentConfigDB).filter(SchoolPaymentConfigDB.school_id == student.school_id).first()
    school_payment_info = {
        "gateway_provider": school_config.gateway_provider if school_config else "MANUAL",
        "upi_vpa": school_config.upi_vpa if school_config else "",
        "upi_account_name": school_config.upi_account_name if school_config else "",
        "bank_name": getattr(school_config, "bank_name", "") or "",
        "bank_account_no": getattr(school_config, "bank_account_no", "") or "",
        "bank_ifsc": getattr(school_config, "bank_ifsc", "") or "",
        "bank_account_holder": getattr(school_config, "bank_account_holder", "") or "",
        "qr_code_url": getattr(school_config, "qr_code_url", "") or "",
        "payment_instructions": getattr(school_config, "payment_instructions", "") or "",
    }

    return {
        "student": {
            "id": str(student.id),
            "name": student.name,
            "admission_no": student.admission_no,
            "grade": student.grade,
            "section": student.section,
        },
        "academic_year": ledger["academic_year"],
        "available_academic_years": ledger["available_academic_years"],
        "summary": ledger["summary"],
        "breakdown": ledger["breakdown"],
        "history": payment_history,
        "school_payment_info": school_payment_info,
    }


# ── Fee Collection (Offline Cashier & Counter) ────────────────
@router.post("/collect")
def record_counter_payment(
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db)
):
    """
    Cashier desk collects fee at school counter.
    Creates atomic FeePaymentDB record and issues official receipt.
    """
    target_school_id = _get_effective_school_id(current_user)
    student_id = payload.get("student_id")
    amount = float(payload.get("amount", 0.0))
    payment_mode = (payload.get("payment_mode") or "CASH").upper()
    fee_structure_id = payload.get("fee_structure_id")
    transaction_ref = payload.get("transaction_ref") or None
    remarks = payload.get("remarks")
    discount_waiver = max(0.0, float(payload.get("discount_waiver", 0.0)))
    fine_waiver = max(0.0, float(payload.get("fine_waiver", 0.0)))
    waiver_reason = (payload.get("waiver_reason") or "").strip() or None
    explicit_fine_paid = payload.get("fine_amount_paid")

    if not student_id or (amount <= 0 and discount_waiver <= 0 and fine_waiver <= 0):
        raise HTTPException(status_code=400, detail="student_id and valid positive amount or waiver are required")

    student = db.query(StudentDB).filter(
        StudentDB.id == student_id,
        StudentDB.school_id == target_school_id
    ).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found in your school")

    fee_structure_ids = payload.get("fee_structure_ids") or []

    if transaction_ref:
        dup_tx = (
            db.query(FeePaymentDB)
            .filter(
                FeePaymentDB.school_id == target_school_id,
                FeePaymentDB.student_id == student_id,
                FeePaymentDB.transaction_ref == transaction_ref,
                FeePaymentDB.gateway_status == "COMPLETED",
            )
            .first()
        )
        if dup_tx:
            raise HTTPException(status_code=409, detail=f"Duplicate transaction reference '{transaction_ref}' already recorded on receipt {dup_tx.receipt_no}")

    # Consolidated / multi-installment payment allocation
    if fee_structure_ids and isinstance(fee_structure_ids, list):
        year_info = resolve_effective_academic_year(db, target_school_id, payload.get("academic_year"))
        eff_year = year_info["effective_academic_year"]
        ledger = compute_student_fee_ledger(db, target_school_id, student, academic_year=eff_year)
        target_rows = [b for b in ledger["breakdown"] if b["structure_id"] in [str(x) for x in fee_structure_ids] and b["net_due"] > 0]
        if not target_rows:
            raise HTTPException(status_code=400, detail="No outstanding balance found on selected installments")
        max_payable = round(sum(b["net_due"] for b in target_rows), 2)
        if amount > max_payable + 0.01:
            raise HTTPException(status_code=400, detail=f"Payment amount ₹{amount} exceeds selected installments balance ₹{max_payable}")

        config = db.query(SchoolPaymentConfigDB).filter(SchoolPaymentConfigDB.school_id == target_school_id).first()
        prefix = config.receipt_prefix if config else "RCP"
        receipt_no = generate_receipt_number(db, target_school_id, prefix=prefix)
        remaining_amt = round(amount, 2)
        created_ids = []
        for idx_r, row in enumerate(target_rows):
            if remaining_amt <= 0:
                break
            alloc = min(remaining_amt, float(row["net_due"]))
            fine_p = round(min(alloc, float(row["late_fine"])), 2)
            base_p = round(max(0.0, alloc - fine_p), 2)
            rec_no_row = receipt_no if idx_r == 0 else f"{receipt_no}-{idx_r + 1}"
            p_row = FeePaymentDB(
                school_id=target_school_id,
                student_id=student_id,
                fee_structure_id=row["structure_id"],
                academic_year=eff_year,
                receipt_no=rec_no_row,
                base_amount_paid=base_p,
                fine_amount_paid=fine_p,
                discount_waiver=0.0,
                fine_waiver=0.0,
                total_paid=round(alloc, 2),
                payment_mode=payment_mode,
                transaction_ref=transaction_ref,
                gateway_status="COMPLETED",
                payment_date=date.today(),
                collected_by=current_user.id,
                remarks=remarks or f"Consolidated receipt {receipt_no}",
            )
            db.add(p_row)
            db.flush()
            created_ids.append(str(p_row.id))
            remaining_amt = round(remaining_amt - alloc, 2)

        from .fee_extensions_api import log_fee_audit
        log_fee_audit(db, target_school_id, current_user, "fee.payment.consolidated", "fee_payment", receipt_no, {"student_id": student_id, "amount": amount, "installments": len(created_ids)})
        db.commit()
        return {
            "status": "ok",
            "receipt_no": receipt_no,
            "payment_id": created_ids[0] if created_ids else None,
            "amount_paid": round(amount, 2),
            "message": f"Consolidated payment recorded across {len(created_ids)} installment(s). Receipt {receipt_no}.",
        }

    struct = None
    if fee_structure_id and fee_structure_id != "ad_hoc":
        struct = db.query(FeeStructureDB).filter(
            FeeStructureDB.id == fee_structure_id,
            FeeStructureDB.school_id == target_school_id,
        ).first()
        if not struct:
            raise HTTPException(status_code=404, detail="Fee structure not found in your school")

    # Allocate payment: settle fine first if fine_amount_paid not explicitly provided
    if explicit_fine_paid is not None:
        fine_paid = max(0.0, min(amount, float(explicit_fine_paid)))
        base_paid = round(max(0.0, amount - fine_paid), 2)
    elif struct is not None:
        ledger = compute_student_fee_ledger(db, target_school_id, student, academic_year=struct.academic_year)
        inst_row = next((i for i in ledger["breakdown"] if i["structure_id"] == str(struct.id)), None)
        if inst_row and amount + discount_waiver + fine_waiver > inst_row["net_due"] + 0.01:
            raise HTTPException(status_code=400, detail=f"Payment amount ₹{amount} exceeds installment payable balance ₹{inst_row['net_due']}")
        remaining_fine = max(0.0, (inst_row["late_fine"] - fine_waiver) if inst_row else 0.0)
        fine_paid = round(min(amount, remaining_fine), 2)
        base_paid = round(max(0.0, amount - fine_paid), 2)
    else:
        fine_paid = 0.0
        base_paid = round(amount, 2)

    year_info = resolve_effective_academic_year(db, target_school_id, payload.get("academic_year"))
    eff_year = struct.academic_year if struct else year_info["effective_academic_year"]

    config = db.query(SchoolPaymentConfigDB).filter(SchoolPaymentConfigDB.school_id == target_school_id).first()
    prefix = config.receipt_prefix if config else "RCP"

    receipt_no = generate_receipt_number(db, target_school_id, prefix=prefix)
    has_waiver = discount_waiver > 0 or fine_waiver > 0

    payment = FeePaymentDB(
        school_id=target_school_id,
        student_id=student_id,
        fee_structure_id=struct.id if struct else None,
        academic_year=eff_year,
        receipt_no=receipt_no,
        base_amount_paid=base_paid,
        fine_amount_paid=fine_paid,
        discount_waiver=discount_waiver,
        fine_waiver=fine_waiver,
        waiver_reason=waiver_reason if has_waiver else None,
        waived_by=current_user.id if has_waiver else None,
        waived_at=datetime.now(timezone.utc) if has_waiver else None,
        total_paid=round(amount, 2),
        payment_mode=payment_mode,
        transaction_ref=transaction_ref,
        gateway_status="COMPLETED",
        payment_date=date.today(),
        collected_by=current_user.id,
        remarks=remarks,
    )
    db.add(payment)
    db.commit()
    db.refresh(payment)

    # Dispatch receipt notification to parent
    try:
        from services.notification_service import dispatch_multi_channel_notification
        parent_link = db.query(ParentStudentDB).filter(ParentStudentDB.student_id == student.id).first()
        if parent_link and parent_link.parent_user_id:
            dispatch_multi_channel_notification(
                db=db,
                school_id=target_school_id,
                user_id=str(parent_link.parent_user_id),
                title="Fee Payment Received",
                message=f"Fee payment of ₹{payment.total_paid:.2f} for {student.name} received successfully. Receipt No: {receipt_no}.",
                event_type="FEE_PAYMENT_CONFIRMED",
                payload={"receipt_no": receipt_no, "amount": payment.total_paid, "student_id": str(student.id)}
            )
    except Exception:
        pass

    return {
        "status": "ok",
        "receipt_no": receipt_no,
        "payment_id": str(payment.id),
        "amount_paid": payment.total_paid,
        "message": f"Payment recorded successfully. Receipt {receipt_no} generated."
    }


@router.post("/waive-fine")
def waive_student_late_fine(
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Record an authorized late fine waiver with user, reason, and timestamp."""
    target_school_id = _get_effective_school_id(current_user)
    student_id = payload.get("student_id")
    fee_structure_id = payload.get("fee_structure_id") or payload.get("structure_id")
    fine_waiver = float(payload.get("fine_waiver") or payload.get("waiver_amount") or 0.0)
    reason = (payload.get("waiver_reason") or payload.get("reason") or "").strip()

    if not student_id or not fee_structure_id or fine_waiver <= 0 or not reason:
        raise HTTPException(status_code=400, detail="student_id, fee_structure_id, positive fine_waiver, and reason are required")

    student = db.query(StudentDB).filter(StudentDB.id == student_id, StudentDB.school_id == target_school_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found in your school")

    struct = db.query(FeeStructureDB).filter(FeeStructureDB.id == fee_structure_id, FeeStructureDB.school_id == target_school_id).first()
    if not struct:
        raise HTTPException(status_code=404, detail="Fee structure not found in your school")

    config = db.query(SchoolPaymentConfigDB).filter(SchoolPaymentConfigDB.school_id == target_school_id).first()
    prefix = config.receipt_prefix if config else "RCP"
    receipt_no = generate_receipt_number(db, target_school_id, prefix=prefix)

    waiver_rec = FeePaymentDB(
        school_id=target_school_id,
        student_id=student.id,
        fee_structure_id=struct.id,
        academic_year=struct.academic_year,
        receipt_no=receipt_no,
        base_amount_paid=0.0,
        fine_amount_paid=0.0,
        discount_waiver=0.0,
        fine_waiver=round(fine_waiver, 2),
        waiver_reason=reason,
        waived_by=current_user.id,
        waived_at=datetime.now(timezone.utc),
        total_paid=0.0,
        payment_mode="WAIVER",
        gateway_status="COMPLETED",
        payment_date=date.today(),
        collected_by=current_user.id,
        remarks=f"Authorized fine waiver: {reason}",
    )
    db.add(waiver_rec)
    db.commit()
    db.refresh(waiver_rec)
    return {
        "status": "ok",
        "receipt_no": receipt_no,
        "fine_waived": waiver_rec.fine_waiver,
        "waived_by": current_user.full_name or current_user.email,
        "waived_at": waiver_rec.waived_at.isoformat() if waiver_rec.waived_at else None,
        "reason": reason,
    }


# ── Online Parent App Checkout Flow ───────────────────────────
@router.post("/orders/create")
def create_online_payment_order(
    payload: dict,
    current_user: UserDB = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    student_id = payload.get("student_id")
    amount = float(payload.get("amount", 0.0))

    if not student_id or amount <= 0:
        raise HTTPException(status_code=400, detail="Invalid payment request")

    student = db.query(StudentDB).filter(StudentDB.id == student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    if (current_user.role or "").strip().lower() in ["parent", "student"]:
        link = db.query(ParentStudentDB).filter(
            ParentStudentDB.parent_user_id == current_user.id,
            ParentStudentDB.student_id == student_id,
            ParentStudentDB.is_verified == True,
            ParentStudentDB.status == "approved",
        ).first()
        if not link:
            raise HTTPException(status_code=403, detail="Unauthorized: You are not linked to this student")
        target_school_id = str(student.school_id)
    else:
        target_school_id = _get_effective_school_id(current_user)
        if str(student.school_id) != target_school_id:
            raise HTTPException(status_code=403, detail="Student not found in your school")

    config = db.query(SchoolPaymentConfigDB).filter(SchoolPaymentConfigDB.school_id == target_school_id).first()

    upi_vpa = config.upi_vpa if config and config.upi_vpa else "school@upi"
    account_name = config.upi_account_name if config and config.upi_account_name else "School Fees"
    order_ref = f"ORD-{int(datetime.now().timestamp())}-{student_id[:6]}"

    upi_uri = (
        f"upi://pay?pa={upi_vpa}&pn={account_name.replace(' ', '%20')}"
        f"&am={amount:.2f}&cu=INR&tr={order_ref}&tn=Fee%20for%20{student.name.replace(' ', '%20')}"
    )

    response_payload = {
        "order_ref": order_ref,
        "amount": amount,
        "amount_paise": int(round(amount * 100)),
        "currency": "INR",
        "upi_vpa": upi_vpa,
        "account_name": account_name,
        "upi_uri": upi_uri,
        "student_name": student.name,
        "gateway_provider": config.gateway_provider if config else "MANUAL",
        "key_id": config.merchant_key if config and config.merchant_key else None,
    }

    if config and config.gateway_provider == "RAZORPAY" and config.merchant_key and config.merchant_secret:
        try:
            raw_secret = decrypt_credential(config.merchant_secret)
            if raw_secret:
                auth_str = base64.b64encode(f"{config.merchant_key}:{raw_secret}".encode("utf-8")).decode("utf-8")
                rzp_body = json.dumps({
                    "amount": int(round(amount * 100)),
                    "currency": "INR",
                    "receipt": order_ref,
                    "notes": {
                        "student_id": str(student_id),
                        "student_name": student.name,
                        "school_id": str(target_school_id),
                    }
                }).encode("utf-8")
                req = urllib.request.Request(
                    "https://api.razorpay.com/v1/orders",
                    data=rzp_body,
                    headers={
                        "Authorization": f"Basic {auth_str}",
                        "Content-Type": "application/json"
                    },
                    method="POST"
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    if resp.status in (200, 201):
                        rzp_res = json.loads(resp.read().decode("utf-8"))
                        response_payload["razorpay_order_id"] = rzp_res.get("id")
        except Exception as e:
            response_payload["gateway_warning"] = f"Gateway order fallback: {str(e)}"

    return response_payload


@router.post("/orders/verify")
def verify_online_payment(
    payload: dict,
    current_user: UserDB = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    student_id = payload.get("student_id")
    amount = float(payload.get("amount", 0.0))
    order_ref = payload.get("order_ref")
    fee_structure_id = payload.get("fee_structure_id")
    utr_ref = (payload.get("utr_ref") or order_ref or "").strip()

    razorpay_order_id = payload.get("razorpay_order_id")
    razorpay_payment_id = payload.get("razorpay_payment_id")
    razorpay_signature = payload.get("razorpay_signature")

    if not student_id or amount <= 0:
        raise HTTPException(status_code=400, detail="Invalid verification request")

    student = db.query(StudentDB).filter(StudentDB.id == student_id).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found")

    if (current_user.role or "").strip().lower() in ["parent", "student"]:
        link = db.query(ParentStudentDB).filter(
            ParentStudentDB.parent_user_id == current_user.id,
            ParentStudentDB.student_id == student_id,
            ParentStudentDB.is_verified == True,
            ParentStudentDB.status == "approved",
        ).first()
        if not link:
            raise HTTPException(status_code=403, detail="Unauthorized: You are not linked to this student")
        target_school_id = str(student.school_id)
    else:
        target_school_id = _get_effective_school_id(current_user)
        if str(student.school_id) != target_school_id:
            raise HTTPException(status_code=403, detail="Student not found in your school")

    struct = None
    if fee_structure_id and fee_structure_id != "ad_hoc":
        struct = db.query(FeeStructureDB).filter(
            FeeStructureDB.id == fee_structure_id,
            FeeStructureDB.school_id == target_school_id,
            FeeStructureDB.grade == student.grade,
        ).first()
        if not struct:
            raise HTTPException(status_code=404, detail="Fee installment not found for this student's class")

    config = db.query(SchoolPaymentConfigDB).filter(SchoolPaymentConfigDB.school_id == target_school_id).first()
    prefix = config.receipt_prefix if config else "RCP"

    payment_mode = "UPI_ONLINE"
    gateway_verified = False

    if razorpay_signature and razorpay_order_id and razorpay_payment_id and config and config.merchant_secret:
        raw_secret = decrypt_credential(config.merchant_secret)
        if raw_secret:
            expected_sig = hmac.new(
                raw_secret.encode("utf-8"),
                f"{razorpay_order_id}|{razorpay_payment_id}".encode("utf-8"),
                hashlib.sha256
            ).hexdigest()
            if not hmac.compare_digest(expected_sig, razorpay_signature):
                raise HTTPException(status_code=400, detail="Cryptographic payment verification failed. Signature mismatch.")
            payment_mode = "RAZORPAY_GATEWAY"
            utr_ref = razorpay_payment_id
            gateway_verified = True

    if not gateway_verified and not utr_ref:
        raise HTTPException(status_code=400, detail="Transaction reference (UTR) is required")

    year_info = resolve_effective_academic_year(db, target_school_id)
    eff_year = struct.academic_year if struct else year_info["effective_academic_year"]

    # Allocate fine first when structure is targeted
    fine_paid = 0.0
    base_paid = round(amount, 2)
    if struct is not None:
        ledger = compute_student_fee_ledger(db, target_school_id, student, academic_year=struct.academic_year)
        inst_row = next((i for i in ledger["breakdown"] if i["structure_id"] == str(struct.id)), None)
        if inst_row:
            fine_paid = round(min(amount, inst_row["late_fine"]), 2)
            base_paid = round(max(0.0, amount - fine_paid), 2)

    receipt_no = generate_receipt_number(db, target_school_id, prefix=prefix)
    final_status = "COMPLETED" if gateway_verified else "PENDING_VERIFICATION"

    payment = FeePaymentDB(
        school_id=target_school_id,
        student_id=student_id,
        fee_structure_id=struct.id if struct else None,
        academic_year=eff_year,
        receipt_no=receipt_no,
        base_amount_paid=base_paid,
        fine_amount_paid=fine_paid,
        discount_waiver=0.0,
        total_paid=round(amount, 2),
        payment_mode=payment_mode,
        transaction_ref=utr_ref,
        gateway_status=final_status,
        payment_date=date.today(),
        remarks=(
            f"Verified online fee payment via {payment_mode}"
            if gateway_verified
            else f"Parent submitted UTR {utr_ref} — awaiting accountant verification"
        ),
    )
    db.add(payment)
    db.commit()
    db.refresh(payment)

    if not gateway_verified:
        return {
            "status": "pending_verification",
            "gateway_status": "PENDING_VERIFICATION",
            "payment_id": str(payment.id),
            "receipt_no": None,
            "payment_mode": payment_mode,
            "verified": False,
            "message": "Payment reference submitted and awaiting school accountant verification. Receipt will be issued once reconciled.",
        }

    # Dispatch receipt notification to parent for verified gateway payment
    try:
        from services.notification_service import dispatch_multi_channel_notification
        parent_link = db.query(ParentStudentDB).filter(ParentStudentDB.student_id == student.id, ParentStudentDB.is_verified == True).first()
        if parent_link and parent_link.parent_user_id:
            dispatch_multi_channel_notification(
                db=db,
                school_id=target_school_id,
                user_id=str(parent_link.parent_user_id),
                title="Fee Payment Verified",
                message=f"Online fee payment of ₹{payment.total_paid:.2f} for {student.name} was successfully verified. Receipt No: {receipt_no}.",
                event_type="FEE_PAYMENT_CONFIRMED",
                payload={"receipt_no": receipt_no, "amount": payment.total_paid, "student_id": str(student.id)}
            )
    except Exception:
        pass

    receipt_hash = hashlib.sha256(f"{receipt_no}:{student_id}:{amount}:academic-salt".encode()).hexdigest()[:16]

    return {
        "status": "ok",
        "gateway_status": "COMPLETED",
        "verified": True,
        "receipt_no": receipt_no,
        "payment_mode": payment_mode,
        "qr_verification_token": receipt_hash,
        "verification_url": f"/fees/verify-receipt/{receipt_no}?token={receipt_hash}",
        "message": "Payment verified and recorded successfully!"
    }


@router.post("/payments/{payment_id}/reconcile")
def reconcile_pending_payment(
    payment_id: str,
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """Accountant/Admin reconciles a PENDING_VERIFICATION parent online payment."""
    target_school_id = _get_effective_school_id(current_user)
    payment = db.query(FeePaymentDB).filter(
        FeePaymentDB.id == payment_id,
        FeePaymentDB.school_id == target_school_id,
    ).first()
    if not payment:
        raise HTTPException(status_code=404, detail="Payment record not found")

    action = (payload.get("action") or "APPROVE").strip().upper()
    if action in ("APPROVE", "COMPLETED", "VERIFY"):
        payment.gateway_status = "COMPLETED"
        payment.collected_by = current_user.id
        payment.updated_by = current_user.id
        payment.updated_at = datetime.now(timezone.utc)
        if payload.get("remarks"):
            payment.remarks = payload.get("remarks")
        db.commit()
        return {"status": "ok", "gateway_status": "COMPLETED", "receipt_no": payment.receipt_no, "message": "Payment verified and receipt issued."}
    else:
        payment.gateway_status = "FAILED"
        payment.updated_by = current_user.id
        payment.updated_at = datetime.now(timezone.utc)
        payment.remarks = payload.get("remarks") or "Rejected during bank reconciliation"
        db.commit()
        return {"status": "ok", "gateway_status": "FAILED", "message": "Payment marked as failed/rejected."}


# ── Counter Offline Collection (Cash / Cheque / Card) ─────────
@router.post("/counter/collect")
def collect_counter_fee(
    payload: dict,
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db)
):
    target_school_id = _get_effective_school_id(current_user)
    student_id = payload.get("student_id")
    amount = float(payload.get("amount", 0.0))
    payment_mode = payload.get("payment_mode", "CASH").upper()
    fee_structure_id = payload.get("fee_structure_id")
    collected_by = current_user.id
    remarks = payload.get("remarks", "Collected at school fee counter")
    cheque_or_ref = payload.get("transaction_ref") or f"CTR-{int(datetime.now().timestamp())}"

    if not student_id or amount <= 0:
        raise HTTPException(status_code=400, detail="student_id and positive amount are required")

    student = db.query(StudentDB).filter(
        StudentDB.id == student_id,
        StudentDB.school_id == target_school_id
    ).first()
    if not student:
        raise HTTPException(status_code=404, detail="Student not found in your school")

    struct = None
    if fee_structure_id and fee_structure_id != "ad_hoc":
        struct = db.query(FeeStructureDB).filter(
            FeeStructureDB.id == fee_structure_id,
            FeeStructureDB.school_id == target_school_id,
        ).first()
    year_info = resolve_effective_academic_year(db, target_school_id, payload.get("academic_year"))
    eff_year = struct.academic_year if struct else year_info["effective_academic_year"]

    config = db.query(SchoolPaymentConfigDB).filter(SchoolPaymentConfigDB.school_id == target_school_id).first()
    prefix = config.receipt_prefix if config else "RCP"
    receipt_no = generate_receipt_number(db, target_school_id, prefix=prefix)

    payment = FeePaymentDB(
        school_id=target_school_id,
        student_id=student_id,
        fee_structure_id=struct.id if struct else None,
        academic_year=eff_year,
        receipt_no=receipt_no,
        base_amount_paid=amount,
        fine_amount_paid=0.0,
        discount_waiver=0.0,
        total_paid=amount,
        payment_mode=payment_mode,
        transaction_ref=cheque_or_ref,
        gateway_status="COMPLETED",
        payment_date=date.today(),
        collected_by=collected_by,
        remarks=remarks,
    )
    db.add(payment)
    db.commit()
    db.refresh(payment)

    try:
        from services.notification_service import dispatch_multi_channel_notification
        parent_link = db.query(ParentStudentDB).filter(ParentStudentDB.student_id == student.id).first()
        if parent_link and parent_link.parent_user_id:
            dispatch_multi_channel_notification(
                db=db,
                school_id=target_school_id,
                user_id=str(parent_link.parent_user_id),
                title="Fee Payment Received",
                message=f"Counter fee payment of ₹{amount:.2f} for {student.name} received. Receipt No: {receipt_no}.",
                event_type="FEE_PAYMENT_CONFIRMED",
                payload={"receipt_no": receipt_no, "amount": amount, "student_id": str(student.id)}
            )
    except Exception:
        pass

    receipt_hash = hashlib.sha256(f"{receipt_no}:{student_id}:{amount}:academic-salt".encode()).hexdigest()[:16]

    return {
        "status": "ok",
        "receipt_no": receipt_no,
        "amount": amount,
        "payment_mode": payment_mode,
        "student_name": student.name,
        "qr_verification_token": receipt_hash,
        "verification_url": f"/fees/verify-receipt/{receipt_no}?token={receipt_hash}",
        "message": f"Cash/Counter fee of ₹{amount:,.2f} recorded for {student.name}. Receipt #{receipt_no} generated."
    }


def _sign_receipt_sig(school_id: str, receipt_no: str) -> str:
    return hmac.new(
        settings.JWT_SECRET_KEY.encode(),
        f"receipt:{school_id}:{receipt_no}".encode(),
        hashlib.sha256,
    ).hexdigest()[:24]


def _verify_receipt_sig(school_id: str, receipt_no: str, sig: str) -> bool:
    expected = _sign_receipt_sig(school_id, receipt_no)
    return hmac.compare_digest(sig, expected)


def _authorize_receipt_access(
    db: Session,
    payment: FeePaymentDB,
    user: Optional[UserDB],
    sig: Optional[str],
    school_id: Optional[str],
):
    if school_id and str(payment.school_id) != str(school_id):
        raise HTTPException(status_code=404, detail="Receipt not found")
    if user is not None:
        require_school_match(user, str(payment.school_id))
        if (user.role or "").strip().lower() == "parent":
            linked = db.query(ParentStudentDB).filter(
                ParentStudentDB.parent_user_id == user.id,
                ParentStudentDB.student_id == payment.student_id,
                ParentStudentDB.is_verified == True,
                ParentStudentDB.status == "approved",
            ).first()
            if not linked:
                raise HTTPException(status_code=403, detail="Access denied for this receipt")
        return
    if sig and _verify_receipt_sig(str(payment.school_id), payment.receipt_no, sig):
        return
    raise HTTPException(status_code=401, detail="Authentication or valid verification signature required")


# ── Official Printable Fee Receipt (HTML / PDF) — MUST precede greedy {receipt_no:path} ──
@router.get("/receipts/{receipt_no:path}/html")
def get_fee_receipt_html(
    receipt_no: str,
    sig: Optional[str] = Query(None),
    school_id: Optional[str] = Query(None),
    user: Optional[UserDB] = Depends(get_current_user_optional),
    db: Session = Depends(get_db)
):
    """
    Renders official, printable HTML fee receipt with school header, logo, stamp & signature.
    Requires authenticated user (matching school & student ownership) or signed verification `sig`.
    """
    q = db.query(FeePaymentDB).filter(FeePaymentDB.receipt_no == receipt_no)
    if user and (user.role or "").strip().lower() != "superadmin" and user.school_id:
        q = q.filter(FeePaymentDB.school_id == user.school_id)
    elif school_id:
        q = q.filter(FeePaymentDB.school_id == school_id)
    payment = q.first()
    if not payment:
        raise HTTPException(status_code=404, detail="Receipt not found")

    _authorize_receipt_access(db, payment, user, sig, school_id)

    student = db.query(StudentDB).filter(StudentDB.id == payment.student_id).first()
    school = db.query(SchoolDB).filter(SchoolDB.id == payment.school_id).first()
    structure = db.query(FeeStructureDB).filter(FeeStructureDB.id == payment.fee_structure_id).first() if payment.fee_structure_id else None
    config = db.query(SchoolPaymentConfigDB).filter(SchoolPaymentConfigDB.school_id == payment.school_id).first()

    receipt_data = {
        "school": {
            "name": school.name if school else "Academic Institution",
            "board": school.board if school else "CBSE",
            "address": school.address if school else "",
            "city": school.city if school else "",
            "state": school.state if school else "",
            "phone": school.phone if school else "",
            "email": school.email if school else "",
            "logo_url": school.logo_url if school else None,
            "stamp_url": school.stamp_url if school else None,
            "signature_url": school.signature_url if school else None,
            "principal_name": school.principal_name if school else "Principal",
        },
        "student": {
            "name": student.name if student else "Scholar",
            "admission_no": student.admission_no if student else "N/A",
            "grade": student.grade if student else "",
            "section": student.section if student else "",
            "father_name": student.father_name if student else "Parent / Guardian",
        },
        "payment": {
            "receipt_no": payment.receipt_no,
            "payment_date": str(payment.payment_date),
            "payment_mode": payment.payment_mode,
            "transaction_ref": payment.transaction_ref,
            "total_paid": payment.total_paid,
            "base_amount": payment.base_amount_paid,
            "fine_amount": payment.fine_amount_paid,
            "discount_waiver": payment.discount_waiver,
            "remarks": payment.remarks,
            "fee_head": structure.fee_head if structure else "Tuition & Academic Fee",
            "installment_name": structure.installment_name if structure else "Academic Term",
            "collected_by": payment.collected_by or "Accounts Section",
        },
        "custom_template_html": config.receipt_template_html if config else None,
        "custom_template_url": config.receipt_template_url if config else None,
    }

    html_content = generate_html_fee_receipt(receipt_data)
    return Response(content=html_content, media_type="text/html")


# ── Printable Official Receipt Endpoint ───────────────────────
@router.get("/receipts/{receipt_no:path}")
def get_fee_receipt(
    receipt_no: str,
    current_user: UserDB = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    role_lower = (current_user.role or "").strip().lower()
    pay_query = db.query(FeePaymentDB).filter(FeePaymentDB.receipt_no == receipt_no)
    if role_lower not in ["parent", "student", "superadmin"]:
        target_school_id = _get_effective_school_id(current_user)
        pay_query = pay_query.filter(FeePaymentDB.school_id == target_school_id)
    payment = pay_query.first()
    if not payment:
        raise HTTPException(status_code=404, detail="Receipt not found")

    if role_lower in ["parent", "student"]:
        link = db.query(ParentStudentDB).filter(
            ParentStudentDB.parent_user_id == current_user.id,
            ParentStudentDB.student_id == payment.student_id,
            ParentStudentDB.is_verified == True,
            ParentStudentDB.status == "approved",
        ).first()
        if not link:
            raise HTTPException(status_code=403, detail="Unauthorized to view this receipt")

    student = db.query(StudentDB).filter(
        StudentDB.id == payment.student_id,
        StudentDB.school_id == payment.school_id
    ).first()
    school = db.query(SchoolDB).filter(SchoolDB.id == payment.school_id).first()
    structure = db.query(FeeStructureDB).filter(FeeStructureDB.id == payment.fee_structure_id).first() if payment.fee_structure_id else None

    is_completed = payment.gateway_status == "COMPLETED"
    receipt_sig = _sign_receipt_sig(str(payment.school_id), payment.receipt_no)
    receipt_hash = (
        hashlib.sha256(f"{receipt_no}:{payment.student_id}:{payment.total_paid}:academic-salt".encode()).hexdigest()[:16]
        if is_completed else None
    )

    return {
        "receipt_no": payment.receipt_no,
        "payment_date": str(payment.payment_date),
        "payment_mode": payment.payment_mode,
        "gateway_status": payment.gateway_status,
        "verified": is_completed,
        "academic_year": getattr(payment, "academic_year", None) or (structure.academic_year if structure else None),
        "transaction_ref": payment.transaction_ref,
        "total_paid": payment.total_paid,
        "base_amount": payment.base_amount_paid,
        "fine_amount": payment.fine_amount_paid,
        "discount_waiver": payment.discount_waiver,
        "fine_waiver": getattr(payment, "fine_waiver", 0.0) or 0.0,
        "remarks": payment.remarks,
        "fee_head": structure.fee_head if structure else "General School Fee",
        "installment_name": structure.installment_name if structure else "Term Installment",
        "qr_verification_token": receipt_hash,
        "receipt_sig": receipt_sig,
        "verification_url": f"/fees/verify-receipt/{receipt_no}?sig={receipt_sig}" if receipt_sig else None,
        "school": {
            "name": school.name if school else "Academic Institution",
            "board": school.board if school else "CBSE",
            "city": school.city if school else "",
            "state": school.state if school else "",
            "phone": school.phone if school else "",
            "logo_url": school.logo_url if school else None,
            "stamp_url": school.stamp_url if school else None,
            "signature_url": school.signature_url if school else None,
            "principal_name": school.principal_name if school else "",
        },
        "student": {
            "name": student.name if student else "Scholar",
            "admission_no": student.admission_no if student else "",
            "grade": student.grade if student else "",
            "section": student.section if student else "",
            "father_name": student.father_name if student else "",
        }
    }


# ── Public QR Receipt Verification Endpoint ───────────────────
@router.get("/verify-receipt/{receipt_no:path}")
def verify_receipt_authenticity(
    receipt_no: str,
    sig: Optional[str] = Query(None),
    school_id: Optional[str] = Query(None),
    user: Optional[UserDB] = Depends(get_current_user_optional),
    db: Session = Depends(get_db)
):
    """
    Verification endpoint scanned via QR code or authenticated portal.
    Requires authenticated user or signed verification `sig`.
    """
    q = db.query(FeePaymentDB).filter(FeePaymentDB.receipt_no == receipt_no)
    if user and (user.role or "").strip().lower() != "superadmin" and user.school_id:
        q = q.filter(FeePaymentDB.school_id == user.school_id)
    elif school_id:
        q = q.filter(FeePaymentDB.school_id == school_id)
    payment = q.first()
    if not payment:
        raise HTTPException(status_code=404, detail="Receipt not found or invalid QR code")

    _authorize_receipt_access(db, payment, user, sig, school_id)

    gw_status = (payment.gateway_status or "").strip().upper()
    if gw_status in ("FAILED", "PENDING_VERIFICATION", "CANCELLED"):
        raise HTTPException(status_code=400, detail=f"Receipt payment status is {gw_status}, not verified")

    student = db.query(StudentDB).filter(StudentDB.id == payment.student_id).first()
    school = db.query(SchoolDB).filter(SchoolDB.id == payment.school_id).first()

    return {
        "status": "VERIFIED_AUTHENTIC",
        "verification_badge": "✓ OFFICIAL CBSE SCHOOL RECEIPT — VERIFIED GENUINE",
        "receipt_no": payment.receipt_no,
        "school_name": school.name if school else "Delhi Public International School",
        "student_name": student.name if student else "Verified Scholar",
        "admission_no": student.admission_no if student else "",
        "class_sec": f"Class {student.grade}-{student.section}" if student else "",
        "amount_paid": f"₹{payment.total_paid:,.2f}",
        "payment_date": str(payment.payment_date),
        "payment_mode": payment.payment_mode,
        "transaction_ref": payment.transaction_ref,
        "verified_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
    }


def _compute_school_fee_totals(db: Session, school_id: str, academic_year: Optional[str] = None) -> Dict[str, Any]:
    """Delegates school-wide fee totals to the centralized fee_ledger_service."""
    return compute_school_fee_overview(db, school_id, academic_year=academic_year)


def _compute_student_fee_summary(db: Session, school_id: str, student: StudentDB, academic_year: Optional[str] = None) -> Dict[str, Any]:
    """Delegates student fee summary to the centralized fee_ledger_service."""
    ledger = compute_student_fee_ledger(db, school_id, student, academic_year=academic_year)
    s = ledger["summary"]
    return {
        "total_expected": s["total_assigned_base_fees"],
        "total_collected": s["total_fee_paid"],
        "remaining_balance": s["total_balance_outstanding"],
        "remaining_base_fees": s["remaining_base_fees"],
        "accrued_fines": s["accrued_fines"],
        "status": s["status"],
    }


@router.get("/submissions/template")
def download_fee_submissions_template(
    grade: Optional[str] = Query(None),
    section: Optional[str] = Query(None),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """
    Downloads a CSV template for class-wise fee submission uploads.
    If grade (and optional section) is provided, pre-populates active students and their current remaining balance.
    """
    target_school_id = _get_effective_school_id(current_user)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "admission_no",
        "student_name",
        "grade",
        "section",
        "fee_head",
        "installment_name",
        "amount_paid",
        "discount_waiver",
        "payment_mode",
        "transaction_ref",
        "payment_date",
        "remarks",
    ])

    if grade:
        q = db.query(StudentDB).filter(
            StudentDB.school_id == target_school_id,
            StudentDB.grade == grade,
            StudentDB.is_active == True,
        )
        if section and section.upper() != "ALL":
            q = q.filter(StudentDB.section == section.upper())
        class_students = q.order_by(StudentDB.roll_no.asc(), StudentDB.name.asc()).all()
        today_iso = date.today().isoformat()
        for st in class_students:
            summary = _compute_student_fee_summary(db, target_school_id, st)
            writer.writerow([
                st.admission_no or "",
                st.name,
                st.grade,
                st.section,
                "",
                "",
                summary["remaining_balance"] if summary["remaining_balance"] > 0 else 0,
                0,
                "CASH",
                "",
                today_iso,
                f"Remaining due: {summary['remaining_balance']}",
            ])
    else:
        writer.writerow(["ADM001", "Aarav Sharma", "10", "A", "Tuition Fee", "Quarter 1 (Apr-Jun)", "7500", "0", "CASH", "", date.today().isoformat(), "Counter collection"])
        writer.writerow(["ADM002", "Priya Verma", "10", "A", "", "", "5000", "500", "UPI_COUNTER", "UPI123456", date.today().isoformat(), "Auto-allocated across pending installments"])

    fname = f"fee_submissions_class_{grade or 'template'}.csv"
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.post("/submissions/import")
async def import_fee_submissions(
    file: UploadFile = File(...),
    grade: Optional[str] = Form(None),
    section: Optional[str] = Form(None),
    default_payment_mode: str = Form("CASH"),
    current_user: UserDB = Depends(require_role(["Admin"])),
    db: Session = Depends(get_db),
):
    """
    Bulk upload class-wise student fee submission details from CSV or Excel (.xlsx/.xls).
    Automatically allocates payments to matching or pending installments and recalculates
    each student's remaining fees, collected balance, and outstanding balance.
    """
    target_school_id = _get_effective_school_id(current_user)
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded file is empty")

    parsed_rows = _read_tabular_rows(raw_bytes, getattr(file, "filename", "") or "submissions.csv")
    if not parsed_rows:
        raise HTTPException(status_code=400, detail="No data rows found in the uploaded file")

    config = db.query(SchoolPaymentConfigDB).filter(SchoolPaymentConfigDB.school_id == target_school_id).first()
    prefix = config.receipt_prefix if config else "RCP"

    # Preload active students in school
    all_students = db.query(StudentDB).filter(
        StudentDB.school_id == target_school_id,
        StudentDB.is_active == True,
    ).all()
    by_adm = {(s.admission_no or "").strip().lower(): s for s in all_students if s.admission_no}
    by_name_class = {
        ((s.name or "").strip().lower(), str(s.grade).strip(), str(s.section).strip().upper()): s
        for s in all_students
    }

    # Preload active structures by grade
    all_structures = db.query(FeeStructureDB).filter(
        FeeStructureDB.school_id == target_school_id,
        FeeStructureDB.is_active == True,
    ).order_by(FeeStructureDB.due_date.asc()).all()
    structs_by_grade: Dict[str, List[FeeStructureDB]] = {}
    for st in all_structures:
        structs_by_grade.setdefault(str(st.grade), []).append(st)

    payments_created = 0
    skipped_duplicates = 0
    total_collected_in_upload = 0.0
    errors: List[str] = []
    touched_students: Dict[str, Dict[str, Any]] = {}

    for row_idx, norm in enumerate(parsed_rows, start=2):
        adm = (norm.get("admission_no") or norm.get("adm_no") or norm.get("roll_no") or "").strip().lower()
        st_name = (norm.get("student_name") or norm.get("name") or "").strip().lower()
        row_grade = (norm.get("grade") or norm.get("class") or grade or "").strip()
        row_sec = (norm.get("section") or section or "A").strip().upper()
        if row_sec == "ALL":
            row_sec = "A"

        student = by_adm.get(adm) if adm else None
        if not student and st_name and row_grade:
            student = by_name_class.get((st_name, row_grade, row_sec))
        if not student:
            errors.append(f"Row {row_idx}: student not found (admission_no='{adm or '-'}', name='{st_name or '-'}')")
            continue

        if grade and str(student.grade) != str(grade):
            errors.append(f"Row {row_idx}: {student.name} belongs to Class {student.grade}, not Class {grade}")
            continue

        amt_str = norm.get("amount_paid") or norm.get("amount") or norm.get("paid") or norm.get("fee_paid") or "0"
        waiver_str = norm.get("discount_waiver") or norm.get("waiver") or norm.get("discount") or "0"
        try:
            amt_paid = float(str(amt_str).replace(",", "") or 0)
            waiver = max(0.0, float(str(waiver_str).replace(",", "") or 0))
        except Exception:
            errors.append(f"Row {row_idx}: invalid amount '{amt_str}'")
            continue

        if amt_paid <= 0 and waiver <= 0:
            continue

        pay_mode = (norm.get("payment_mode") or norm.get("mode") or default_payment_mode or "CASH").strip().upper()
        tx_ref = (norm.get("transaction_ref") or norm.get("ref") or norm.get("cheque_no") or "").strip() or None
        remarks = (norm.get("remarks") or "Class-wise bulk fee upload").strip()
        pay_date_str = norm.get("payment_date") or norm.get("date") or ""
        try:
            pay_date = _parse_fee_due_date(pay_date_str) if pay_date_str else date.today()
        except ValueError:
            pay_date = date.today()

        fee_head_filter = (norm.get("fee_head") or norm.get("head") or "").strip().lower()
        inst_filter = (norm.get("installment_name") or norm.get("installment") or norm.get("term") or "").strip().lower()

        # Compute current per-structure paid amounts for this student
        grade_structs = structs_by_grade.get(str(student.grade), [])
        existing_payments = db.query(FeePaymentDB).filter(
            FeePaymentDB.student_id == student.id,
            FeePaymentDB.school_id == target_school_id,
            FeePaymentDB.gateway_status == "COMPLETED",
        ).all()
        paid_by_sid: Dict[str, float] = {}
        for ep in existing_payments:
            if ep.fee_structure_id:
                k = str(ep.fee_structure_id)
                paid_by_sid[k] = paid_by_sid.get(k, 0.0) + float(ep.base_amount_paid or 0.0) + float(ep.discount_waiver or 0.0)

        # Order candidate structures: exact match first, then remaining unpaid in due_date order
        exact_matches = []
        other_unpaid = []
        for fs in grade_structs:
            rem = max(0.0, float(fs.total_amount or 0.0) - paid_by_sid.get(str(fs.id), 0.0))
            head_ok = (not fee_head_filter) or (fee_head_filter in (fs.fee_head or "").lower())
            inst_ok = (not inst_filter) or (inst_filter in (fs.installment_name or "").lower())
            if fee_head_filter or inst_filter:
                if head_ok and inst_ok:
                    exact_matches.append((fs, rem))
                elif rem > 0:
                    other_unpaid.append((fs, rem))
            elif rem > 0:
                other_unpaid.append((fs, rem))

        alloc_queue = exact_matches + other_unpaid
        rem_cash = amt_paid
        rem_waiver = waiver
        row_receipts = []

        if alloc_queue:
            for fs, inst_rem in alloc_queue:
                if rem_cash <= 0 and rem_waiver <= 0:
                    break
                # If no remaining due on this specific matched installment and it's the only exact match, still record on it if nothing else left
                cap = inst_rem if inst_rem > 0 else (rem_cash + rem_waiver if len(alloc_queue) == 1 else 0.0)
                if cap <= 0:
                    continue
                waive_here = min(rem_waiver, cap)
                rem_waiver -= waive_here
                cash_here = min(rem_cash, max(0.0, cap - waive_here))
                rem_cash -= cash_here
                if cash_here <= 0 and waive_here <= 0:
                    continue

                # Deduplicate repeated CSV uploads
                dup_q = db.query(FeePaymentDB).filter(
                    FeePaymentDB.school_id == target_school_id,
                    FeePaymentDB.student_id == student.id,
                    FeePaymentDB.fee_structure_id == fs.id,
                    FeePaymentDB.payment_date == pay_date,
                    FeePaymentDB.base_amount_paid == round(cash_here, 2),
                    FeePaymentDB.payment_mode == pay_mode,
                    FeePaymentDB.gateway_status == "COMPLETED",
                )
                if tx_ref:
                    dup_tx = db.query(FeePaymentDB).filter(
                        FeePaymentDB.school_id == target_school_id,
                        FeePaymentDB.student_id == student.id,
                        FeePaymentDB.transaction_ref == tx_ref,
                        FeePaymentDB.gateway_status == "COMPLETED",
                    ).first()
                    if dup_tx:
                        skipped_duplicates += 1
                        rem_cash = 0.0
                        rem_waiver = 0.0
                        break
                if dup_q.first():
                    skipped_duplicates += 1
                    rem_cash = 0.0
                    rem_waiver = 0.0
                    break

                rcp_no = generate_receipt_number(db, target_school_id, prefix=prefix)
                db.add(FeePaymentDB(
                    school_id=target_school_id,
                    student_id=student.id,
                    fee_structure_id=fs.id,
                    academic_year=fs.academic_year,
                    receipt_no=rcp_no,
                    base_amount_paid=round(cash_here, 2),
                    fine_amount_paid=0.0,
                    discount_waiver=round(waive_here, 2),
                    total_paid=round(cash_here, 2),
                    payment_mode=pay_mode,
                    transaction_ref=tx_ref,
                    gateway_status="COMPLETED",
                    payment_date=pay_date,
                    collected_by=current_user.id,
                    remarks=remarks,
                ))
                db.flush()
                payments_created += 1
                total_collected_in_upload += cash_here
                row_receipts.append(rcp_no)

        # Any leftover cash/waiver after clearing all installments -> ad-hoc payment
        if rem_cash > 0 or rem_waiver > 0:
            rcp_no = generate_receipt_number(db, target_school_id, prefix=prefix)
            db.add(FeePaymentDB(
                school_id=target_school_id,
                student_id=student.id,
                fee_structure_id=None,
                receipt_no=rcp_no,
                base_amount_paid=round(rem_cash, 2),
                fine_amount_paid=0.0,
                discount_waiver=round(rem_waiver, 2),
                total_paid=round(rem_cash, 2),
                payment_mode=pay_mode,
                transaction_ref=tx_ref,
                gateway_status="COMPLETED",
                payment_date=pay_date,
                remarks=remarks,
            ))
            db.flush()
            payments_created += 1
            total_collected_in_upload += rem_cash
            row_receipts.append(rcp_no)

        sid_key = str(student.id)
        entry = touched_students.setdefault(sid_key, {
            "student_id": sid_key,
            "student_name": student.name,
            "admission_no": student.admission_no,
            "grade": student.grade,
            "section": student.section,
            "paid_now": 0.0,
            "waiver_now": 0.0,
            "receipt_nos": [],
        })
        entry["paid_now"] = round(entry["paid_now"] + amt_paid, 2)
        entry["waiver_now"] = round(entry["waiver_now"] + waiver, 2)
        entry["receipt_nos"].extend(row_receipts)

    db.commit()

    # Recompute each touched student's remaining & collected balances
    student_summaries = []
    for sid_key, entry in touched_students.items():
        st_obj = db.query(StudentDB).filter(StudentDB.id == sid_key).first()
        summary = _compute_student_fee_summary(db, target_school_id, st_obj) if st_obj else {}
        student_summaries.append({**entry, **summary})

    updated_overview = _compute_school_fee_totals(db, target_school_id)
    try:
        from services.websocket_manager import manager
        manager.emit_school_data_updated(target_school_id, "fees")
    except Exception:
        pass
    return {
        "status": "ok",
        "processed_students": len(student_summaries),
        "payments_created": payments_created,
        "imported": payments_created,
        "skipped_duplicates": skipped_duplicates,
        "total_collected_in_upload": round(total_collected_in_upload, 2),
        "student_summaries": student_summaries,
        "updated_overview": updated_overview,
        "errors": errors[:25],
        "message": f"Recorded {payments_created} payment(s) for {len(student_summaries)} student(s) (₹{total_collected_in_upload:,.2f} collected).",
    }


# ── Executive Overview for Admin ──────────────────────────────
@router.get("/overview")
def get_fee_overview(
    academic_year: Optional[str] = None,
    grade: Optional[str] = None,
    section: Optional[str] = None,
    fee_head: Optional[str] = None,
    student_id: Optional[str] = None,
    current_user: UserDB = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Executive financial KPI summary reconciled with student ledgers:
    Expected base, base collected, outstanding base, accrued fines, fines collected,
    approved waivers, net outstanding payable, future installments, and recent receipts.
    """
    target_school_id = _get_effective_school_id(current_user)
    totals = compute_school_fee_overview(
        db,
        target_school_id,
        academic_year=academic_year,
        grade=grade,
        section=section,
        fee_head=fee_head,
        student_id=student_id,
    )

    recent_payments = db.query(FeePaymentDB).filter(
        FeePaymentDB.school_id == target_school_id,
        FeePaymentDB.gateway_status == "COMPLETED",
    ).order_by(FeePaymentDB.created_at.desc()).limit(6).all()

    pending_verifications_q = db.query(FeePaymentDB).filter(
        FeePaymentDB.school_id == target_school_id,
        FeePaymentDB.gateway_status == "PENDING_VERIFICATION",
    ).order_by(FeePaymentDB.created_at.desc()).all()

    formatted_recent = []
    for p in recent_payments:
        st = db.query(StudentDB).filter(
            StudentDB.id == p.student_id,
            StudentDB.school_id == target_school_id
        ).first()
        formatted_recent.append({
            "receipt_no": p.receipt_no,
            "student_name": st.name if st else "Scholar",
            "grade": st.grade if st else "",
            "section": st.section if st else "",
            "amount": p.total_paid,
            "mode": p.payment_mode,
            "date": str(p.payment_date),
        })

    formatted_pending = []
    for p in pending_verifications_q:
        st = db.query(StudentDB).filter(StudentDB.id == p.student_id, StudentDB.school_id == target_school_id).first()
        fs = db.query(FeeStructureDB).filter(FeeStructureDB.id == p.fee_structure_id).first() if p.fee_structure_id else None
        formatted_pending.append({
            "id": str(p.id),
            "payment_id": str(p.id),
            "student_id": str(p.student_id),
            "student_name": st.name if st else "Scholar",
            "admission_no": st.admission_no if st else "",
            "grade": st.grade if st else "",
            "section": st.section if st else "",
            "fee_head": fs.fee_head if fs else "Fee Payment",
            "amount": p.total_paid,
            "payment_mode": p.payment_mode,
            "transaction_ref": p.transaction_ref,
            "payment_date": str(p.payment_date),
            "date": str(p.payment_date),
        })

    return {
        **totals,
        "recent_payments": formatted_recent,
        "pending_verifications": formatted_pending,
    }


from .fee_extensions_api import router as _fee_extensions_router  # noqa: E402
from .fee_csv_preview_api import router as _fee_csv_preview_router  # noqa: E402
router.include_router(_fee_extensions_router)
router.include_router(_fee_csv_preview_router)
