"""
Timetable Substitution model — daily AI-managed substitute teacher allocations when a teacher is on leave.
"""
from sqlalchemy import Column, String, Integer, Date, DateTime, Boolean, ForeignKey, UniqueConstraint
from sqlalchemy.orm import relationship
from db.base import Base, GUID
import uuid
from datetime import datetime, timezone


class TimetableSubstitutionDB(Base):
    __tablename__ = "timetable_substitutions"

    id = Column(GUID, primary_key=True, default=uuid.uuid4)
    school_id = Column(GUID, ForeignKey("schools.id", ondelete="CASCADE"), nullable=False, index=True)
    substitution_date = Column(Date, nullable=False, index=True)
    timetable_slot_id = Column(GUID, ForeignKey("timetable_slots.id", ondelete="CASCADE"), nullable=False)
    grade = Column(String(10), nullable=False)
    section = Column(String(10), nullable=False)
    period_number = Column(Integer, nullable=False)
    start_time = Column(String(10), nullable=False)
    end_time = Column(String(10), nullable=False)
    subject_id = Column(GUID, ForeignKey("subjects.id", ondelete="SET NULL"), nullable=True)
    absent_teacher_id = Column(GUID, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    substitute_teacher_id = Column(GUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    reason = Column(String(300), nullable=True)
    assigned_by_ai = Column(Boolean, default=True, nullable=False)
    status = Column(String(20), default="ASSIGNED", nullable=False)  # ASSIGNED | UNASSIGNED | CANCELLED
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    created_by = Column(GUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        UniqueConstraint("school_id", "substitution_date", "timetable_slot_id", name="uq_substitution_date_slot"),
    )

    subject = relationship("Subject")
    absent_teacher = relationship("UserDB", foreign_keys=[absent_teacher_id])
    substitute_teacher = relationship("UserDB", foreign_keys=[substitute_teacher_id])
