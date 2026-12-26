"""Explicit destinations of one lecture. Registered on the existing application Base.

Never cascade-delete audience rows when a timetable entry or a material goes
away. No rows means an old, unscoped lecture. A missing or archived target
must always mean that a scoped lecture is no longer available to that batch.
"""
import re

from sqlalchemy import Column, Integer, String, Index, and_, or_, exists, func
from database import Base
from models import Batch, Lecture, Material, TimetableEntry


# Legacy slots may only have a chapter title. Allow codes like Mission75
# and MockTest_2, but never match "mission" in "Admission" or "test" in "Latest".
# Keep the same marker grammar in mvs_app.js (_isTest).
_TIMETABLE_TEST_TITLE = re.compile(
    r'(?<![a-z])(?:(?:mock|unit|pre|post|chapter|mcq|weekly|practice|class|subjective)?tests?'
    r'|testseries|mission|mock|pyqs?|subjective|assessments?)(?![a-z])',
    re.IGNORECASE | re.ASCII,
)


def timetable_test_title(title):
    return bool(_TIMETABLE_TEST_TITLE.search(str(title or "")))


def timetable_test_slot(entry):
    """Check explicit slot types and legacy titles. Callers handle exam links separately."""
    kind = (getattr(entry, "entry_type", "") or "").strip().lower()
    return kind in ("event", "test", "exam") or timetable_test_title(getattr(entry, "chapter", ""))


class LectureAudience(Base):
    __tablename__ = "lecture_audience"
    lecture_id = Column(Integer, primary_key=True)
    batch_id = Column(Integer, primary_key=True)
    entry_id = Column(Integer, nullable=True, index=True)
    notes_id = Column(Integer, nullable=True)
    grade = Column(String(5), nullable=True)
    __table_args__ = (Index("ix_lecture_audience_batch", "batch_id", "lecture_id"),)


def unscoped():
    return ~exists().where(LectureAudience.lecture_id == Lecture.id).correlate(Lecture)


def live_batch():
    return and_(Batch.active.isnot(False), Batch.archived_at.is_(None),
                func.lower(func.coalesce(Batch.status, "")).notin_(("archived", "inactive", "draft")))


def visible_to(batches, grade):
    """Legacy visibility is unchanged. Each explicit destination is identified
    by its own batch and timetable entry, or by the class notes when standalone.
    These source records follow the app's existing batch restart lifecycle.
    """
    a, t, m = LectureAudience, TimetableEntry, Material
    if not batches:
        return unscoped()
    live = exists().where(Batch.id == a.batch_id, live_batch()).correlate(a)
    linked = exists().where(t.id == a.entry_id, t.batch_id == a.batch_id,
                            t.archive_gen_id.is_(None),
                            or_(t.status.is_(None), t.status.in_(("", "approved")))).correlate(a)
    standalone = exists().where(m.id == a.notes_id, m.batch_id == a.batch_id,
                                m.archive_gen_id.is_(None),
                                or_(m.approval_status.is_(None),
                                    m.approval_status != "rejected")).correlate(a)
    allowed = exists().where(a.lecture_id == Lecture.id, a.batch_id.in_(batches), live,
                             or_(linked, and_(a.entry_id.is_(None), standalone))).correlate(Lecture)
    if grade:
        allowed = allowed.where(or_(a.grade.is_(None), a.grade == grade))
    return or_(unscoped(), allowed)

