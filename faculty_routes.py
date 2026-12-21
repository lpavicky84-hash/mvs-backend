"""Student faculty directory, teacher qualifications and MVS support routes.

Legacy faculty_messages stay in place. They do not appear in the admin
inbox and are no longer writable or readable from the portal APIs.
"""
from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import Column, ForeignKey, Integer, String, func, or_, select
from sqlalchemy.orm import defer

from category_models import Category, TeacherCategory
from database import Base
from models import TeacherProfile as Teacher, User, UserRole
from student_routes import _student_cls, _cls_digits
import subjects_registry as subjects
from team_chat_routes import router as team_router


class Qualification(Base):
    __tablename__ = "teacher_qualifications"
    teacher_id = Column(Integer, ForeignKey("teacher_profiles.id", ondelete="CASCADE"), primary_key=True)
    qualification = Column(String(500), nullable=False)


def qualifications(db):
    return dict(db.query(Qualification.teacher_id, Qualification.qualification).all())


def set_qualification(db, teacher_id, value):
    """Called inside the section-guarded admin transaction. Empty clears it."""
    if not isinstance(value, str) or len(value.strip()) > 500 or "\x00" in value:
        raise HTTPException(422, "Use up to 500 characters for the qualification.")
    row = db.get(Qualification, teacher_id)
    value = value.strip()
    if value:
        if not row:
            row = Qualification(teacher_id=teacher_id)
            db.add(row)
        row.qualification = value
    elif row:
        db.delete(row)


def _key(label, cls):
    """Separate classes and ambiguous NIOS codes even when display labels coincide."""
    if not isinstance(label, str) or not label.strip() or len(label) > 120 or not cls:
        return None
    key = subjects.canon_key(label, cls)
    if key.startswith("c"):
        # Explicit subject codes take priority in the registry. A code from
        # another class cannot authorize a conversation in this one.
        _, level = subjects._BY_CODE.get(key[1:], (None, None))
        if level and level != cls:
            return None
    elif key.startswith("u") and subjects.canon_subject(label) is not None:
        # Known only to the opposite class. Do not reinterpret this one as a
        # custom subject just because a legacy teacher lacks a class label.
        return None
    if key.endswith(":") or key.startswith("n"):
        return None
    return cls + ":" + key


def _names(value):
    if isinstance(value, str):
        value = value.replace("|", ",").split(",")
    if not isinstance(value, (list, tuple)):
        return []
    return [s.strip() for s in (value or []) if isinstance(s, str) and s.strip()]


def _directory(db, display=False):
    """Build one class-aware index per request. Never fetch photo contents."""
    cols = [Teacher.id, Teacher.subject_classes, Teacher.subjects]
    if display:
        cols.extend([Teacher.gender, User.name, Qualification.qualification,
                     (func.length(Teacher.photo_b64) > 0).label("has_photo")])
    # A legacy teacher may predate workspace assignments. Once assigned,
    # inactive NIOS or college-only memberships cannot receive NIOS questions.
    assigned = (select(TeacherCategory.id).where(TeacherCategory.teacher_id == Teacher.id)
                .correlate(Teacher).exists())
    nios = (select(TeacherCategory.id).join(Category, Category.id == TeacherCategory.category_id)
            .where(TeacherCategory.teacher_id == Teacher.id, TeacherCategory.status == "active",
                   Category.internal_key == "nios", Category.status == "active")
            .correlate(Teacher).exists())
    query = db.query(*cols).join(User, User.id == Teacher.user_id).filter(or_(~assigned, nios))
    if display:
        query = query.outerjoin(Qualification, Qualification.teacher_id == Teacher.id)
    specific, general = {}, {}
    for tp in query.filter(User.role == UserRole.teacher, User.is_active.is_(True)).order_by(Teacher.id):
        # Do not use the denormalized flat names to undo a class restriction.
        pairs = []
        if not tp.subject_classes:
            pairs = [(s, None) for s in _names(tp.subjects)]
        elif isinstance(tp.subject_classes, list):
            for entry in tp.subject_classes:
                if not isinstance(entry, dict):
                    continue
                raw = entry.get("class") or entry.get("class_level") or entry.get("class_name")
                level = _cls_digits(raw)
                if not raw or level:
                    pairs.append((entry.get("subject"), level))
        for name, declared in pairs:
            lookup = specific if declared else general
            for level in ([declared] if declared else ("10", "12")):
                key = _key(name, level)
                if key:
                    lookup.setdefault(key, {})[tp.id] = tp
    # A named class assignment wins over legacy flat aliases. If two teachers
    # tie, show both profiles but never route private text by guessing.
    return {**general, **specific}


def _subjects(sp):
    cls = _student_cls(sp)
    result = {}
    for name in _names(sp.subjects):
        key = _key(name, cls)
        if key:
            result.setdefault(key, name)
    return result


def my_teachers(db, sp):
    if sp.blocked:
        raise HTTPException(403, "This student account is unavailable.")
    mine = _subjects(sp)
    if not _names(sp.subjects):
        return []
    directory = _directory(db, display=True)
    if not _student_cls(sp):
        # A legacy student may be missing a class. Preserve a unique teacher's
        # public card, but never guess which class should have a private thread.
        for name in _names(sp.subjects):
            keys = [_key(name, level) for level in ("10", "12")]
            ids = {tid for key in keys for tid in directory.get(key, {})}
            if len(ids) == 1:
                mine.setdefault(next(key for key in keys if key in directory), name)
    results = []
    for key, name in mine.items():
        for tp in directory.get(key, {}).values():
            results.append(dict(teacher_id=tp.id, name=tp.name, subject=name,
                                has_photo=bool(tp.has_photo), qualification=tp.qualification or "",
                                suffix="Ma'am" if (tp.gender or "").lower() == "female" else "Sir",
                                unread=0, chat_enabled=False))
    return results


def resolve_doubt(db, sp, subject, preferred=0):
    """Use the same live class and subject directory as My Teachers.

    An explicitly selected teacher must still match when the student sends.
    Unassigned questions retain the existing academic admin fallback.
    """
    if sp.blocked:
        raise HTTPException(403, "This student account is unavailable.")
    level = _student_cls(sp)
    key = _key(subject, level)
    if key not in _subjects(sp) and subject.strip() not in _names(sp.subjects):
        raise HTTPException(422, "Choose one of your enrolled subjects.")
    candidates = _directory(db)
    if level:
        matches = candidates.get(key, {})
    else:
        matches = {tid: row for cls in ("10", "12")
                   for tid, row in candidates.get(_key(subject, cls), {}).items()}
        if len(matches) != 1:
            matches = {}
    if preferred and preferred not in matches:
        raise HTTPException(409, "This teacher assignment has changed. Please select the subject again.")
    tid = preferred or (next(iter(matches)) if len(matches) == 1 else None)
    if not tid:
        return None
    return db.query(Teacher).options(defer(Teacher.photo_b64)).filter_by(id=tid).one()


def _private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/api", tags=["MVS Team"], dependencies=[Depends(_private)])
router.include_router(team_router)
