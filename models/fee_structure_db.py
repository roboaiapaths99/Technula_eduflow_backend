"""
Fee Structure model — grade-wise fee components, installment terms, and due dates.
"""
from sqlalchemy import Column, String, Float, Integer, Boolean, DateTime, Date, ForeignKey
from db.base import Base, GUID
import uuid
from datetime import datetime, timezone


class FeeStructureDB(Base):
    __tablename__ = "fee_structures"

    id = Column(GUID, primary_key=True, default=uuid.uuid4)
    school_id = Column(GUID, ForeignKey("schools.id", ondelete="CASCADE"), nullable=False, index=True)
    fee_code = Column(String(60), nullable=True, index=True)  # e.g. "TUI-6-Q1", "TRN-R1"
    academic_year = Column(String(20), nullable=False)       # "2026-27"
    grade = Column(String(10), nullable=False)               # "6" or "ALL"
    target_section = Column(String(20), nullable=True)       # "ALL", "A", "B", or None
    fee_head = Column(String(100), nullable=False)           # "Tuition Fee", "Transport", "Lab & Library"
    applicability_type = Column(String(30), default="MANDATORY", nullable=False, index=True)  # MANDATORY | OPTIONAL_SERVICE | ACTIVITY_GROUP | INDIVIDUAL
    service_group_identifier = Column(String(100), nullable=True)  # e.g. "Route-1", "Robotics Club"
    billing_frequency = Column(String(30), default="QUARTERLY", nullable=True)  # MONTHLY | QUARTERLY | HALF_YEARLY | ANNUAL | ONE_TIME | CUSTOM
    total_amount = Column(Float, nullable=False)             # 25000.00
    installment_name = Column(String(50), nullable=False)    # "Term 1", "Quarter 2", "Annual"
    due_date = Column(Date, nullable=False)                  # 2026-04-15
    grace_period_days = Column(Integer, default=7, nullable=False)
    late_fine_per_day = Column(Float, default=50.0, nullable=False)
    max_fine = Column(Float, nullable=True)  # Optional cap on accrued late fine
    clear_fine_on_base_pay = Column(Boolean, default=False, nullable=False)
    is_optional = Column(Boolean, default=False, nullable=False) # Legacy flag kept in sync with applicability_type != MANDATORY
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
