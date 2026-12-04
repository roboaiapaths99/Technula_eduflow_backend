"""
Subject model — enhanced with school_id, curriculum level/class/stream applicability, core/elective type, and active status.
"""
import json
from sqlalchemy import Column, String, Integer, Boolean, Text, DateTime, ForeignKey, Index
from sqlalchemy.orm import relationship
from db.base import Base, GUID
import uuid
from datetime import datetime, timezone


class Subject(Base):
    __tablename__ = "subjects"

    id = Column(GUID, primary_key=True, default=uuid.uuid4)
    school_id = Column(GUID, ForeignKey("schools.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(100), nullable=False)
    code = Column(String(20), nullable=True)
    sort_order = Column(Integer, default=0, nullable=False)
    applicable_levels_json = Column(Text, nullable=True)  # e.g. ["LEVEL_1", "LEVEL_2"]
    applicable_grades_json = Column(Text, nullable=True)  # e.g. ["6", "7", "8"]
    applicable_sections_json = Column(Text, nullable=True)  # Optional section exceptions e.g. ["A", "B"]
    applicable_streams_json = Column(Text, nullable=True)  # e.g. ["Science", "Commerce"]
    subject_type = Column(String(20), default="core", nullable=False)  # core | elective
    is_active = Column(Boolean, default=True, nullable=False)
    creation_source = Column(String(40), default="manual", nullable=True)  # manual | timetable_import
    review_status = Column(String(30), default="reviewed", nullable=True)  # reviewed | pending_review
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_subjects_school_active", "school_id", "is_active"),
    )

    # Relationships
    school = relationship("SchoolDB", back_populates="subjects")
    marks = relationship("Mark", back_populates="subject", cascade="all, delete-orphan")

    def _parse_json_list(self, raw: str | None) -> list[str]:
        if not raw:
            return []
        try:
            data = json.loads(raw)
            return [str(x).strip() for x in data if str(x).strip()]
        except Exception:
            return []

    def get_applicable_levels(self) -> list[str]:
        return self._parse_json_list(self.applicable_levels_json)

    def get_applicable_grades(self) -> list[str]:
        return self._parse_json_list(self.applicable_grades_json)

    def get_applicable_sections(self) -> list[str]:
        return self._parse_json_list(self.applicable_sections_json)

    def get_applicable_streams(self) -> list[str]:
        return self._parse_json_list(self.applicable_streams_json)
