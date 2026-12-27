"""Explicit destinations of one lecture. Registered on the existing application Base.

Never cascade-delete audience rows when a timetable entry or a material goes
away. No rows means an old, unscoped lecture. A missing or archived target
must always mean that a scoped lecture is no longer available to that batch.
"""
import re

from sqlalchemy import Column, Integer, String, Index, and_, or_, exists, func
from database import Base
from models import Batch, Lecture, Material, TimetableEntry



# Local timetable times are IST civil times, independent of the server's timezone.
# Keep this grammar aligned with et24Minutes / et24Pair in mvs_app.js.
_TT_CLOCK = re.compile(
    r"([0-9]{1,2})(?:\s*[:.：]\s*([0-9]{2})(?::00)?)?\s*([ap]\.?\s*m\.?)?",
    re.I,
)


def clock_minutes(value):
    """A single wall-clock time in minutes, or None. Midnight is zero."""
    m = _TT_CLOCK.fullmatch(str(value if value is not None else "").strip())
    if not m or not (m[2] or m[3]):
        return None
    h, mi = int(m[1]), int(m[2] or 0)
    if h > 23 or mi > 59:
        return None
    # For 00 and 13..23 the 24-hour value is unambiguous. Some legacy
    # forms appended a meridiem anyway, e.g. "15:00 PM".
    if m[3] and 1 <= h <= 12:
        h = h % 12 + (12 if m[3][0].lower() == "p" else 0)
    return h * 60 + mi


def _clock_format(minutes):
    if minutes is None:
        return ""
    h, mi = divmod(minutes, 60)
    return f"{h % 12 or 12}:{mi:02d} {'PM' if h >= 12 else 'AM'}"


def clock_label(value):
    return _clock_format(clock_minutes(value))


def _clock_pair(value):
    parts = re.split(r"\s*(?:[-–—]|\bto\b)\s*", str(value or "").strip(), flags=re.I)
    if len(parts) != 2:
        return None
    a, b = map(clock_minutes, parts)
    if a is None or b is None:
        return None
    # Shared suffix in "4:30 - 5:30 PM". Keep 11:30 - 12:30 PM across noon.
    if (not re.search("[ap]", parts[0], re.I) and re.search("[ap]", parts[1], re.I)
            and 60 <= a < 780):
        a = (a % 720) + (720 if a % 720 + 720 < b or a % 720 >= b else 0)
    return a, b


def clock_start(value):
    m = clock_minutes(value)
    if m is not None:
        return m
    pair = _clock_pair(value)
    return pair[0] if pair else None


def clock_sort(value):
    start = clock_start(value)
    return start if start is not None else 1440


def _clock_normalize(value, allow_range):
    label = clock_label(value)
    if label or not allow_range:
        return label
    pair = _clock_pair(value)
    return " – ".join(map(_clock_format, pair)) if pair else ""


def clock_display(value):
    """Normalize older rows on read without mutating history or losing labels."""
    return _clock_normalize(value, True) or value


def clock_input(value, allow_empty=False, allow_range=False):
    """Validate new input instead of silently shifting a class or accepting junk."""
    if allow_empty and (value is None or isinstance(value, str) and not value.strip()):
        return ""
    label = _clock_normalize(value, allow_range)
    if not label:
        from fastapi import HTTPException
        raise HTTPException(400, "Enter a valid time such as 3:00 PM or 15:00 (IST).")
    return label


def clock_excel(value):
    """An Excel time-only cell is stored as a fraction of a day."""
    raw = str(value if value is not None else "").strip()
    if re.fullmatch(r"0(?:\.[0-9]+)?|\.[0-9]+", raw):
        return _clock_format(min(1439, int(float(raw) * 1440 + 0.5)))
    return clock_display(raw)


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

