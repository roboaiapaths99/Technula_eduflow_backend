"""
Exam model — enhanced with academic_year, exam_code, multi-class/section applicability,
date range, passing policy, and controlled examination lifecycle.
"""
import json
import uuid
from datetime import datetime, timezone
from sqlalchemy import Column, String, Float, Boolean, Date, DateTime, Text, ForeignKey, Index
from sqlalchemy.orm import relationship
from db.base import Base, GUID


class Exam(Base):
    __tablename__ = "exams"

    id = Column(GUID, primary_key=True, default=uuid.uuid4)
    school_id = Column(GUID, ForeignKey("schools.id", ondelete="CASCADE"), nullable=False, index=True)
    academic_year = Column(String(20), default="2025-26", nullable=True)
    name = Column(String(255), nullable=False)
    exam_code = Column(String(40), nullable=True)
    exam_type = Column(String(50), nullable=True)  # Unit Test, Half Yearly, Pre-Board, Annual
    term = Column(String(50), nullable=False)
    grade = Column(String(10), nullable=False)  # Primary/legacy grade
    applicable_levels_json = Column(Text, nullable=True)
    applicable_grades_json = Column(Text, nullable=True)
    applicable_sections_json = Column(Text, nullable=True)
    date = Column(Date, nullable=False)
    start_date = Column(Date, nullable=True)
    end_date = Column(Date, nullable=True)
    total_marks = Column(Float, nullable=False)
    passing_percentage = Column(Float, default=33.0, nullable=True)
    instructions = Column(Text, nullable=True)
    lifecycle_status = Column(String(30), default="DRAFT", nullable=True)
    schedule_published = Column(Boolean, default=False, nullable=True)
    schedule_published_at = Column(DateTime(timezone=True), nullable=True)
    is_published = Column(Boolean, default=False, nullable=False)
    results_published_at = Column(DateTime(timezone=True), nullable=True)
    needs_review = Column(Boolean, default=False, nullable=True)
    idempotency_key = Column(String(100), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_exams_school_ay_status", "school_id", "academic_year", "lifecycle_status"),
    )

    # Relationships
    school = relationship("SchoolDB", back_populates="exams")
    marks = relationship("Mark", back_populates="exam", cascade="all, delete-orphan")
    papers = relationship("ExamPaperDB", back_populates="exam", cascade="all, delete-orphan")

    def _parse_json_list(self, raw: str | None) -> list[str]:
        if not raw:
            return []
        try:
            return [str(x).strip() for x in json.loads(raw) if str(x).strip()]
        except Exception:
            return []

    def get_applicable_levels(self) -> list[str]:
        return self._parse_json_list(self.applicable_levels_json)

    def get_applicable_grades(self) -> list[str]:
        g = self._parse_json_list(self.applicable_grades_json)
        return g if g else ([str(self.grade)] if self.grade else [])

    def get_applicable_sections(self) -> list[str]:
        return self._parse_json_list(self.applicable_sections_json)
