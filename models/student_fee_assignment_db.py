"""
Student Fee Assignment model — tracks optional services, clubs/activities, and individual charges
assigned to specific students with effective date ranges, proration, and custom amount overrides.
"""
from sqlalchemy import Column, String, Float, Boolean, DateTime, ForeignKey, Text
from db.base import Base, GUID
import uuid
from datetime import datetime, timezone


class StudentFeeAssignmentDB(Base):
    __tablename__ = "student_fee_assignments"

    id = Column(GUID, primary_key=True, default=uuid.uuid4)
    school_id = Column(GUID, ForeignKey("schools.id", ondelete="CASCADE"), nullable=False, index=True)
    student_id = Column(GUID, ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    fee_structure_id = Column(GUID, ForeignKey("fee_structures.id", ondelete="CASCADE"), nullable=False, index=True)
    academic_year = Column(String(20), nullable=False, index=True)
    assignment_type = Column(String(30), default="OPTIONAL_SERVICE", nullable=False)  # MANDATORY | OPTIONAL_SERVICE | ACTIVITY_GROUP | INDIVIDUAL
    service_group_identifier = Column(String(100), nullable=True)
    custom_amount = Column(Float, nullable=True)
    effective_start_date = Column(String(20), nullable=True)  # YYYY-MM-DD
    effective_end_date = Column(String(20), nullable=True)    # YYYY-MM-DD
    proration_factor = Column(Float, default=1.0, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False, index=True)
    discontinued_at = Column(DateTime(timezone=True), nullable=True)
    assigned_by = Column(GUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)
