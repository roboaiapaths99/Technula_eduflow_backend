"""
Timetable Version / Draft & Document Reference model (Phase 5).
Stores uploaded source document metadata, draft/published/archived snapshots, and version history.
"""
import uuid
from datetime import datetime, timezone
from sqlalchemy import Column, String, Integer, Text, DateTime, ForeignKey, Index
from db.base import Base, GUID


class TimetableVersionDB(Base):
    __tablename__ = "timetable_versions"

    id = Column(GUID, primary_key=True, default=uuid.uuid4)
    school_id = Column(GUID, ForeignKey("schools.id", ondelete="CASCADE"), nullable=False, index=True)
    academic_year = Column(String(20), default="2025-26", nullable=False)
    grade = Column(String(10), nullable=False)
    section = Column(String(10), nullable=False)
    version_number = Column(Integer, default=1, nullable=False)
    status = Column(String(20), default="DRAFT", nullable=False)  # DRAFT | PUBLISHED | ARCHIVED
    source_filename = Column(String(255), nullable=True)
    source_file_path = Column(String(500), nullable=True)
    source_mime_type = Column(String(100), nullable=True)
    slots_json = Column(Text, default="[]", nullable=False)
    created_by = Column(GUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    published_by = Column(GUID, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    published_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_timetable_ver_school_cls_status", "school_id", "academic_year", "grade", "section", "status"),
    )
