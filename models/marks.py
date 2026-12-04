"""
Mark model — enhanced with paper_id, explicit entry_status (PENDING/ENTERED/ABSENT/EXEMPTED),
review_status (DRAFT/SUBMITTED/RETURNED/APPROVED/PUBLISHED), theory/practical split, and remarks.
"""
import uuid
from datetime import datetime, timezone
from sqlalchemy import Column, String, Float, DateTime, ForeignKey, UniqueConstraint, Index
from sqlalchemy.orm import relationship
from db.base import Base, GUID


class Mark(Base):
    __tablename__ = "marks"

    id = Column(GUID, primary_key=True, default=uuid.uuid4)
    school_id = Column(GUID, ForeignKey("schools.id", ondelete="CASCADE"), nullable=False, index=True)
    student_id = Column(GUID, ForeignKey("students.id", ondelete="CASCADE"), nullable=False, index=True)
    exam_id = Column(GUID, ForeignKey("exams.id", ondelete="CASCADE"), nullable=False, index=True)
    paper_id = Column(GUID, ForeignKey("exam_papers.id", ondelete="SET NULL"), nullable=True, index=True)
    subject_id = Column(GUID, ForeignKey("subjects.id", ondelete="CASCADE"), nullable=False, index=True)
    marks_obtained = Column(Float, nullable=True)
    max_marks = Column(Float, nullable=False)
    theory_marks = Column(Float, nullable=True)
    practical_marks = Column(Float, nullable=True)
    grade_letter = Column(String(5), nullable=True)
    entry_status = Column(String(20), default="ENTERED", nullable=True)   # PENDING | ENTERED | ABSENT | EXEMPTED
    review_status = Column(String(20), default="DRAFT", nullable=True)    # DRAFT | SUBMITTED | RETURNED | APPROVED | PUBLISHED
    remarks = Column(String(255), nullable=True)
    uploaded_by = Column(GUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("student_id", "exam_id", "subject_id", name="uq_student_exam_subject"),
        Index("ix_marks_school_exam_paper", "school_id", "exam_id", "paper_id", "entry_status"),
    )

    # Relationships
    student = relationship("StudentDB", back_populates="marks")
    exam = relationship("Exam", back_populates="marks")
    subject = relationship("Subject", back_populates="marks")
