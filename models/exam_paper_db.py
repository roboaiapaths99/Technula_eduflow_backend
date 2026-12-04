"""
ExamPaper model — Subject-wise examination scheduling and marking configuration (Phase 6).
"""
import uuid
from datetime import datetime, timezone
from sqlalchemy import Column, String, Float, Date, DateTime, Text, ForeignKey, UniqueConstraint, Index
from sqlalchemy.orm import relationship
from db.base import Base, GUID


class ExamPaperDB(Base):
    __tablename__ = "exam_papers"

    id = Column(GUID, primary_key=True, default=uuid.uuid4)
    school_id = Column(GUID, ForeignKey("schools.id", ondelete="CASCADE"), nullable=False, index=True)
    exam_id = Column(GUID, ForeignKey("exams.id", ondelete="CASCADE"), nullable=False, index=True)
    subject_id = Column(GUID, ForeignKey("subjects.id", ondelete="CASCADE"), nullable=False, index=True)
    grade = Column(String(10), nullable=False)
    section = Column(String(10), default="ALL", nullable=False)
    exam_date = Column(Date, nullable=True)
    start_time = Column(String(20), nullable=True)
    end_time = Column(String(20), nullable=True)
    max_marks = Column(Float, default=100.0, nullable=False)
    passing_marks = Column(Float, default=33.0, nullable=False)
    theory_max_marks = Column(Float, nullable=True)
    practical_max_marks = Column(Float, nullable=True)
    room_number = Column(String(60), nullable=True)
    instructions = Column(Text, nullable=True)
    paper_status = Column(String(30), default="DRAFT", nullable=False)  # DRAFT | MARKS_ENTRY_OPEN | SUBMITTED | RETURNED | APPROVED | PUBLISHED
    return_reason = Column(Text, nullable=True)
    submitted_by = Column(GUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    submitted_at = Column(DateTime(timezone=True), nullable=True)
    approved_by = Column(GUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("exam_id", "grade", "section", "subject_id", name="uq_exam_paper_class_subj"),
        Index("ix_exam_papers_school_exam_grade", "school_id", "exam_id", "grade", "section"),
    )

    exam = relationship("Exam", back_populates="papers")
    subject = relationship("Subject")

    @property
    def subject_name(self) -> str:
        return self.subject.name if self.subject else ""

    @property
    def subject_code(self) -> str:
        return self.subject.code if self.subject and self.subject.code else ""

    @property
    def room(self) -> str:
        return self.room_number or ""
