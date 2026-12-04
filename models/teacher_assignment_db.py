"""
Teacher-Class assignment — enhanced with academic_year, curriculum_level_id, stream, role_type, subject_id, and active status.
"""
from sqlalchemy import Column, String, Boolean, DateTime, ForeignKey, UniqueConstraint, Index
from sqlalchemy.orm import relationship
from db.base import Base, GUID
import uuid
from datetime import datetime, timezone


class TeacherAssignmentDB(Base):
    __tablename__ = "teacher_assignments"

    id = Column(GUID, primary_key=True, default=uuid.uuid4)
    school_id = Column(GUID, ForeignKey("schools.id", ondelete="CASCADE"), nullable=False, index=True)
    academic_year = Column(String(20), default="2025-26", nullable=False)
    teacher_user_id = Column(GUID, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    curriculum_level_id = Column(GUID, ForeignKey("curriculum_levels.id", ondelete="SET NULL"), nullable=True, index=True)
    grade = Column(String(10), nullable=False)
    section = Column(String(10), nullable=False)
    stream = Column(String(50), nullable=True)
    role_type = Column(String(30), default="ClassTeacher", nullable=False)  # ClassTeacher, SubjectTeacher, AttendanceManager
    subject_id = Column(GUID, ForeignKey("subjects.id", ondelete="SET NULL"), nullable=True)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "school_id", "academic_year", "teacher_user_id", "grade", "section", "role_type", "subject_id",
            name="uq_teacher_assignment",
        ),
        Index("ix_teacher_assign_school_year_active", "school_id", "academic_year", "is_active"),
    )

    # Relationships
    teacher = relationship("UserDB", back_populates="teacher_assignments", foreign_keys=[teacher_user_id])
