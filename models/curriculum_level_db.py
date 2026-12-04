"""
School-specific Curriculum Levels (e.g., Level 1: Classes 1-8, Level 2: 9-10, Level 3: 11-12).
Supports configurable grades and senior-secondary streams per school.
"""
import json
import uuid
from datetime import datetime, timezone
from sqlalchemy import Column, String, Integer, Boolean, DateTime, Text, ForeignKey, UniqueConstraint, Index
from sqlalchemy.orm import Session
from db.base import Base, GUID


DEFAULT_CURRICULUM_LEVELS = [
    {
        "level_code": "LEVEL_1",
        "name": "Level 1 (Classes 1–8)",
        "description": "Primary & Middle School (Classes 1 to 8)",
        "applicable_grades": ["1", "2", "3", "4", "5", "6", "7", "8"],
        "streams": [],
        "sort_order": 1,
    },
    {
        "level_code": "LEVEL_2",
        "name": "Level 2 (Classes 9–10)",
        "description": "Secondary School (Classes 9 to 10)",
        "applicable_grades": ["9", "10"],
        "streams": [],
        "sort_order": 2,
    },
    {
        "level_code": "LEVEL_3",
        "name": "Level 3 (Classes 11–12)",
        "description": "Senior Secondary (Classes 11 to 12 with Streams)",
        "applicable_grades": ["11", "12"],
        "streams": ["Science", "Commerce", "Humanities"],
        "sort_order": 3,
    },
]


class CurriculumLevelDB(Base):
    __tablename__ = "curriculum_levels"

    id = Column(GUID, primary_key=True, default=uuid.uuid4)
    school_id = Column(GUID, ForeignKey("schools.id", ondelete="CASCADE"), nullable=False, index=True)
    level_code = Column(String(30), nullable=False)
    name = Column(String(100), nullable=False)
    description = Column(String(255), nullable=True)
    applicable_grades_json = Column(Text, default="[]", nullable=False)
    streams_json = Column(Text, default="[]", nullable=True)
    sort_order = Column(Integer, default=1, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("school_id", "level_code", name="uq_curriculum_level_school_code"),
        Index("ix_curriculum_levels_school_active", "school_id", "is_active"),
    )

    def get_grades(self) -> list[str]:
        try:
            data = json.loads(self.applicable_grades_json or "[]")
            return [str(g).strip() for g in data if str(g).strip()]
        except Exception:
            return []

    def get_streams(self) -> list[str]:
        try:
            data = json.loads(self.streams_json or "[]")
            return [str(s).strip() for s in data if str(s).strip()]
        except Exception:
            return []


def ensure_default_curriculum_levels(db: Session, school_id) -> list[CurriculumLevelDB]:
    """Idempotently ensure default Level 1, Level 2, Level 3 exist for a school."""
    existing = (
        db.query(CurriculumLevelDB)
        .filter(CurriculumLevelDB.school_id == school_id)
        .order_by(CurriculumLevelDB.sort_order.asc())
        .all()
    )
    if existing:
        return existing

    created = []
    for item in DEFAULT_CURRICULUM_LEVELS:
        lvl = CurriculumLevelDB(
            school_id=school_id,
            level_code=item["level_code"],
            name=item["name"],
            description=item["description"],
            applicable_grades_json=json.dumps(item["applicable_grades"]),
            streams_json=json.dumps(item["streams"]),
            sort_order=item["sort_order"],
            is_active=True,
        )
        db.add(lvl)
        created.append(lvl)
    db.commit()
    for lvl in created:
        db.refresh(lvl)
    return created
