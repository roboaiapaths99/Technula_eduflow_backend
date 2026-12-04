"""
Student Concession & Scholarship model — fixed or percentage-based scholarships,
sibling discounts, individual concessions, adjustments, and refunds.
"""
from sqlalchemy import Column, String, Float, Boolean, DateTime, ForeignKey, Text
from db.base import Base, GUID
import uuid
from datetime import datetime, timezone


class StudentConcessionDB(Base):
    __tablename__ = "student_concessions"

    id = Column(GUID, primary_key=True, default=uuid.uuid4)
    school_id = Column(GUID, ForeignKey("schools.id", ondelete="CASCADE"), nullable=False, index=True)
    student_id = Column(GUID, ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    fee_structure_id = Column(GUID, ForeignKey("fee_structures.id", ondelete="CASCADE"), nullable=True, index=True)
    academic_year = Column(String(20), nullable=False, index=True)
    concession_type = Column(String(30), default="CONCESSION", nullable=False)  # SCHOLARSHIP | SIBLING_DISCOUNT | CONCESSION | ADJUSTMENT | REFUND
    calculation_mode = Column(String(20), default="FIXED", nullable=False)     # FIXED | PERCENTAGE
    value = Column(Float, nullable=False)
    reason = Column(Text, nullable=False)
    approved_by = Column(String(150), nullable=False)
    approved_by_user_id = Column(GUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    effective_date = Column(String(20), nullable=False)
    is_active = Column(Boolean, default=True, nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
