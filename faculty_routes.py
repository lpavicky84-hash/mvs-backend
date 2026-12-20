"""Student-initiated, one-to-one academic conversations.

Only IDs from the authenticated principal and the live subject directory can
identify a thread. No contact details, arbitrary recipient, or attachments.
Both new tables register with the application's existing metadata.create_all.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import (Boolean, Column, DateTime, ForeignKey, Index, Integer,
                        String, Text, UniqueConstraint, case, func, or_, select)
from sqlalchemy.exc import IntegrityError

from category_models import Category, TeacherCategory
from database import Base, get_db
from models import (Batch, StudentBatch, StudentProfile as Student, TeacherProfile as Teacher,
                    User, UserRole, ist_iso, ist_today)
from security import get_student, get_teacher
from student_routes import _student_cls, _cls_digits, get_student_profile
import subjects_registry as subjects


class Qualification(Base):
    __tablename__ = "teacher_qualifications"
    teacher_id = Column(Integer, ForeignKey("teacher_profiles.id", ondelete="CASCADE"), primary_key=True)
    qualification = Column(String(500), nullable=False)


class Message(Base):
    __tablename__ = "faculty_messages"
    id = Column(Integer, primary_key=True)
    teacher_id = Column(Integer, ForeignKey("teacher_profiles.id", ondelete="CASCADE"), nullable=False)
    student_id = Column(Integer, ForeignKey("student_profiles.id", ondelete="CASCADE"), nullable=False)
    subject_key = Column(String(130), nullable=False)
    sender = Column(String(7), nullable=False)
    client_id = Column(String(64), nullable=False)
    text = Column(Text, nullable=False)
    created_at = Column(DateTime, nullable=False)
    seen = Column(Boolean, nullable=False, default=False)
    __table_args__ = (
        UniqueConstraint("teacher_id", "student_id", "sender", "client_id", name="uq_faculty_send"),
        Index("ix_faculty_thread", "teacher_id", "student_id", "subject_key", "id"),
        Index("ix_faculty_student_messages", "student_id", "sender", "created_at"),
        Index("ix_faculty_teacher_messages", "teacher_id", "sender", "created_at"),
        Index("ix_faculty_student_unread", "student_id", "sender", "seen", "teacher_id", "subject_key"),
    )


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


def _active_students(db):
    """Both primary and additional enrolments count. A display name alone does not."""
    today = ist_today()
    memberships = select(StudentBatch.batch_id).where(StudentBatch.student_id == Student.id).correlate(Student)
    active = select(Batch.id).where(
        or_(Batch.id == Student.batch_id, Batch.id.in_(memberships)),
        Batch.active.is_(True), Batch.archived_at.is_(None),
        or_(Batch.status.is_(None), Batch.status.notin_(["archived", "completed", "draft", "upcoming"])),
        or_(Batch.start_date.is_(None), Batch.start_date <= today),
        or_(Batch.end_date.is_(None), Batch.end_date >= today),
        or_(Batch.class_level.is_(None), Batch.class_level == "", Batch.class_level == Student.class_level)
    ).correlate(Student).exists()
    return (db.query(Student.id, Student.subjects, Student.class_level, Student.class_name,
                     Student.batch_name, User.name.label("student_name"))
            .join(User, User.id == Student.user_id)
            .filter(User.role == UserRole.student, User.is_active.is_(True),
                    Student.blocked.isnot(True), active))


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
    enrolled = bool(mine) and _active_students(db).filter(Student.id == sp.id).first() is not None
    if not _student_cls(sp):
        # A legacy student may be missing a class. Preserve a unique teacher's
        # public card, but never guess which class should have a private thread.
        for name in _names(sp.subjects):
            keys = [_key(name, level) for level in ("10", "12")]
            ids = {tid for key in keys for tid in directory.get(key, {})}
            if len(ids) == 1:
                mine.setdefault(next(key for key in keys if key in directory), name)
    unread = {}
    if enrolled:
        unread = {(tid, key): count for tid, key, count in
                  db.query(Message.teacher_id, Message.subject_key, func.count(Message.id))
                  .filter_by(student_id=sp.id, sender="teacher", seen=False)
                  .group_by(Message.teacher_id, Message.subject_key)}
    results = []
    for key, name in mine.items():
        matches = directory.get(key, {})
        enabled = enrolled and len(matches) == 1
        for tp in matches.values():
            results.append(dict(teacher_id=tp.id, name=tp.name, subject=name,
                                has_photo=bool(tp.has_photo), qualification=tp.qualification or "",
                                suffix="Ma'am" if (tp.gender or "").lower() == "female" else "Sir",
                                unread=unread.get((tp.id, key), 0) if enabled else 0, chat_enabled=enabled))
    return results


def _private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(prefix="/api", tags=["Faculty messages"], dependencies=[Depends(_private)])


def _teacher_id(db, user):
    tid = db.query(Teacher.id).filter(Teacher.user_id == user.id).scalar()
    if not tid:
        raise HTTPException(403, "Teacher profile unavailable.")
    return tid


def _student_pair(other_id: int, db=Depends(get_db), user=Depends(get_student)):
    return get_student_profile(user, db).id, other_id, "student"


def _teacher_pair(other_id: int, db=Depends(get_db), user=Depends(get_teacher)):
    return other_id, _teacher_id(db, user), "teacher"


def _thread(db, pair, name):
    sid, tid, role = pair
    denied = HTTPException(403, "This conversation is unavailable.")
    sp = _active_students(db).filter(Student.id == sid).first()
    if not sp:
        raise denied
    key = _key(name, _student_cls(sp))
    if not key or _subjects(sp).get(key) != name.strip():
        raise denied
    if set(_directory(db).get(key, {})) != {tid}:
        raise denied
    query = db.query(Message).filter_by(student_id=sid, teacher_id=tid, subject_key=key)
    if role == "teacher" and not query.with_entities(Message.id).filter(Message.sender == "student").first():
        raise denied
    return query, key


def _public(m):
    return dict(id=m.id, sender=m.sender, text=m.text, created_at=ist_iso(m.created_at), read=m.seen)


class NewMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1, max_length=120)
    text: str = Field(min_length=1, max_length=1500)
    client_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,64}$")


class Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1, max_length=120)
    through: int = Field(gt=0, le=2147483647)


def _conversation(prefix, participant):
    """Shared contract, separate authenticated student and teacher routes."""
    routes = APIRouter(prefix=prefix)

    @routes.get("/{other_id}")
    def history(subject: str = Query(min_length=1, max_length=120),
                after: Optional[int] = Query(None, ge=0, le=2147483647),
                before: Optional[int] = Query(None, gt=0, le=2147483647),
                db=Depends(get_db), pair=Depends(participant)):
        if after is not None and before is not None:
            raise HTTPException(422, "Choose either after or before.")
        thread, _ = _thread(db, pair, subject)
        read_through = (thread.with_entities(func.max(Message.id))
                        .filter(Message.sender == pair[2], Message.seen.is_(True)).scalar() or 0)
        if after is not None:
            page = thread.filter(Message.id > after).order_by(Message.id.asc())
        else:
            page = thread.filter(Message.id < before) if before is not None else thread
            page = page.order_by(Message.id.desc())
        rows = page.limit(51).all()
        messages = [_public(row) for row in rows[:50]]
        if after is None:
            messages.reverse()
        return dict(messages=messages, read_through=read_through, has_more=len(rows) > 50)

    @routes.post("/{other_id}")
    def send(payload: NewMessage, db=Depends(get_db), pair=Depends(participant)):
        text = payload.text.strip()
        if not text or "\x00" in text:
            raise HTTPException(422, "Enter a message.")
        _, key = _thread(db, pair, payload.subject)
        sid, tid, sender = pair
        identity = dict(teacher_id=tid, student_id=sid, sender=sender, client_id=payload.client_id)
        previous = db.query(Message).filter_by(**identity)

        def existing(row):
            if not row or row.subject_key != key or row.text != text:
                raise HTTPException(409, "Message reference already used. Please try again.")
            return {"message": _public(row)}

        sent = previous.first()
        if sent:
            return existing(sent)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        owner = Message.teacher_id == tid if sender == "teacher" else Message.student_id == sid
        recent = db.query(Message.id).filter(owner, Message.sender == sender,
                                             Message.created_at >= now - timedelta(minutes=1))
        if recent.offset(29).first():
            raise HTTPException(429, "Please wait a minute before sending another message.")
        item = Message(**identity, text=text, subject_key=key, created_at=now)
        db.add(item)
        try:
            db.flush()
            data = _public(item)
            db.commit()
        except IntegrityError:
            db.rollback()
            # A parallel retry may already have committed this client ID.
            return existing(previous.first())
        return {"message": data}

    @routes.post("/{other_id}/read")
    def read(payload: Receipt, db=Depends(get_db), pair=Depends(participant)):
        thread, _ = _thread(db, pair, payload.subject)
        if not thread.with_entities(Message.id).filter(Message.id == payload.through).first():
            raise HTTPException(422, "Unknown message in conversation.")
        thread.filter(Message.id <= payload.through, Message.sender != pair[2],
                      Message.seen.is_(False)).update({Message.seen: True}, synchronize_session=False)
        db.commit()
        return {"ok": True}

    router.include_router(routes)


_conversation("/student/teacher-chat", _student_pair)
_conversation("/teacher/student-chat", _teacher_pair)


def _total_unread(db, tid, directory=None):
    """Count every eligible unread thread without fetching any message bodies."""
    counts = (db.query(Message.student_id, Message.subject_key, func.count(Message.id).label("total"))
              .filter_by(teacher_id=tid, sender="student", seen=False)
              .group_by(Message.student_id, Message.subject_key).subquery())
    rows = (_active_students(db).join(counts, counts.c.student_id == Student.id)
            .add_columns(counts.c.subject_key, counts.c.total).all())
    if not rows:
        return 0
    if directory is None:
        directory = _directory(db)
    return sum(row.total for row in rows if set(directory.get(row.subject_key, {})) == {tid}
               and row.subject_key in _subjects(row))


@router.get("/teacher/student-chats")
def inbox(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
          badge: bool = False, db=Depends(get_db), user=Depends(get_teacher)):
    tid = _teacher_id(db, user)
    if badge:
        return {"unread_total": _total_unread(db, tid)}
    unread = case(((Message.sender == "student") & Message.seen.is_(False), 1), else_=0)
    groups = (db.query(func.max(Message.id).label("latest"), func.sum(unread).label("unread"))
              .filter(Message.teacher_id == tid)
              .group_by(Message.student_id, Message.subject_key)
              .order_by(func.max(Message.id).desc()).offset(offset).limit(limit + 1).subquery())
    page = (db.query(Message, groups.c.unread).join(groups, groups.c.latest == Message.id)
            .order_by(Message.id.desc()).all())
    visible = page[:limit]
    threads = []
    directory = None
    if visible:
        directory = _directory(db)
        students = {s.id: s for s in _active_students(db).filter(
            Student.id.in_({m.student_id for m, _ in visible}))}
        for message, count in visible:
            sp = students.get(message.student_id)
            key = message.subject_key
            if not sp or set(directory.get(key, {})) != {tid}:
                continue
            label = _subjects(sp).get(key)
            if label:
                threads.append(dict(student_id=sp.id, student_name=sp.student_name,
                                    class_level=_student_cls(sp), batch_name=sp.batch_name or "",
                                    subject=label, last_message=message.text[:160],
                                    last_at=ist_iso(message.created_at), unread=count))
    result = {"threads": threads, "has_more": len(page) > limit, "next_offset": offset + limit}
    if not offset:
        result["unread_total"] = (_total_unread(db, tid, directory) if result["has_more"]
                                  else sum(t["unread"] for t in threads))
    return result
