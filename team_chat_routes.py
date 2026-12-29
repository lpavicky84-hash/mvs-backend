"""Private, two-way MVS support. Included under faculty_routes.router (/api).

Support never uses faculty messages or the public materials bucket. File bytes
live in separate, bounded database chunks, so the inbox and history queries
cannot load them. A message and all of its files commit in one transaction.
"""
import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from threading import RLock
from time import monotonic
from urllib.parse import parse_qsl, urlsplit

import team_link_preview

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
import json
import logging
import re
from typing import Optional
import unicodedata
from urllib.parse import quote
import zipfile
import zlib

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import FormParser, MultiPartException, MultiPartParser
from sqlalchemy import (Boolean, Column, DateTime, ForeignKey, Index, Integer,
                        LargeBinary, String, Text, UniqueConstraint, and_, case, exists, func, or_)
from sqlalchemy.dialects.mysql import MEDIUMBLOB, VARCHAR
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

from database import Base, get_db
from models import StudentProfile as Student, User, UserRole
from security import get_admin, get_student
from student_routes import get_student_profile, _student_cls


_LIMIT = 15 * 1024 * 1024
_CHUNK = 512 * 1024
_MAX_ID = 2147483647
_REMOVED = "This message was deleted"
_audit = logging.getLogger("mvs.team_chat")
_CHARSET = {"mysql_charset": "utf8mb4"}
_PRIVATE = {"Cache-Control": "private, no-store", "Vary": "Authorization",
            "X-Content-Type-Options": "nosniff"}


class TeamMessage(Base):
    __tablename__ = "mvs_team_messages"
    id = Column(Integer, primary_key=True)
    student_id = Column(Integer, ForeignKey("student_profiles.id", ondelete="CASCADE"), nullable=False)
    sender = Column(String(7), nullable=False)
    actor_id = Column(Integer, nullable=False)  # preserve the replying admin ID for internal audit
    client_id = Column(String(64).with_variant(VARCHAR(64, charset="ascii", collation="ascii_bin"), "mysql"),
                       nullable=False)
    fingerprint = Column(String(64), nullable=False)
    text = Column(Text, nullable=False)
    preview = Column(String(165), nullable=False)
    file_bytes = Column(Integer, nullable=False)
    created_at = Column(DateTime, nullable=False)
    seen = Column(Boolean, nullable=False, default=False)
    __table_args__ = (
        UniqueConstraint("student_id", "sender", "actor_id", "client_id", name="uq_mvs_team_send"),
        Index("ix_mvs_team_thread", "student_id", "id"),
        Index("ix_mvs_team_seen", "sender", "seen", "student_id", "id"),
        Index("ix_mvs_team_budget", "student_id", "sender", "created_at"),
        _CHARSET,
    )


class TeamFile(Base):
    __tablename__ = "mvs_team_files"
    __table_args__ = _CHARSET
    id = Column(Integer, primary_key=True)
    message_id = Column(Integer, ForeignKey("mvs_team_messages.id", ondelete="CASCADE"),
                        nullable=False, index=True)
    name = Column(String(180), nullable=False)
    size = Column(Integer, nullable=False)
    mime = Column(String(110), nullable=False)


class TeamChunk(Base):
    __tablename__ = "mvs_team_file_chunks"
    file_id = Column(Integer, ForeignKey("mvs_team_files.id", ondelete="CASCADE"), primary_key=True)
    part = Column(Integer, primary_key=True)
    data = Column(LargeBinary().with_variant(MEDIUMBLOB(), "mysql").with_variant(MEDIUMBLOB(), "mariadb"),
                  nullable=False)


def _private(response: Response):
    response.headers.update(_PRIVATE)


router = APIRouter(tags=["MVS Team support"], dependencies=[Depends(_private)])


def _can_reply(user):
    access = getattr(user, "allowed_sections", ())
    return user.role == UserRole.admin and user.is_active and (
        access is None or (isinstance(access, (list, tuple)) and "teamchat" in access))


def _inbox_admin(user=Depends(get_admin)):
    if not _can_reply(user):
        raise HTTPException(403, "Student inbox access required.")
    return user.id


@dataclass(frozen=True)
class _Thread:
    student_id: int
    role: str
    actor_id: int
    # Capture the owner before reading an upload. None means historical access only.
    owner_id: Optional[int]


def _single_profile():
    # Older installations could have more than one profile for a single login.
    # Never deliver to a profile the student may not be able to open.
    other = aliased(Student)
    return ~exists().where(other.user_id == Student.user_id, other.id != Student.id).correlate(Student)


def _deliverable():
    return and_(User.role == UserRole.student, User.is_active.is_(True),
                Student.blocked.is_not(True), _single_profile())


def _student(db=Depends(get_db), user=Depends(get_student)):
    if user.role != UserRole.student or not user.is_active:
        raise HTTPException(403, "This account is unavailable.")
    # Repeated polling should not load the whole profile, including its
    # credentials. For legacy duplicate logins, preserve canonical selection.
    rows = (db.query(Student.id, Student.user_id, Student.blocked)
            .filter(Student.user_id == user.id).limit(2).all())
    if not rows:
        raise HTTPException(404, "Student profile not found.")
    profile = rows[0] if len(rows) == 1 else get_student_profile(user, db)
    if profile.blocked or profile.user_id != user.id:
        raise HTTPException(403, "This account is unavailable.")
    return _Thread(profile.id, "student", user.id, user.id)


def _admin(student_id: int, actor=Depends(_inbox_admin), db=Depends(get_db)):
    if not 0 < student_id <= _MAX_ID:
        raise HTTPException(404, "Support conversation not found.")
    row = (db.query(Student.user_id, _deliverable().label("can_send"))
           .select_from(Student).join(User, User.id == Student.user_id)
           .filter(Student.id == student_id, User.role == UserRole.student).first())
    # A picker selection can open an empty history without inserting anything.
    # Retain read-only access to existing correspondence for disabled accounts.
    if not row or (not row.can_send and not db.query(TeamMessage.id).filter_by(student_id=student_id).first()):
        raise HTTPException(404, "Support conversation not found.")
    return _Thread(student_id, "admin", actor, row.user_id if row.can_send else None)


def _iso(when):
    return when.isoformat(timespec="milliseconds") + "Z"


def _has_content():
    # A valid send always has nonempty text or at least one nonempty file.
    # Keeping an empty envelope after removal preserves message and retry IDs.
    return or_(TeamMessage.file_bytes > 0, func.length(TeamMessage.text) > 0)


def _incoming(db, role, sid=None):
    query = db.query(TeamMessage).filter_by(sender="admin" if role == "student" else "student",
                                            seen=False)
    # Only team messages can be removed. Keep the full admin count index-only.
    if role == "student":
        query = query.filter(_has_content())
    return query if sid is None else query.filter_by(student_id=sid)


def _total(query):
    return query.with_entities(func.count(TeamMessage.id)).scalar() or 0


@router.get("/student/team-chat-unread")
def student_unread(pair=Depends(_student), db=Depends(get_db)):
    return {"unread": _total(_incoming(db, "student", pair.student_id))}


@router.get("/admin/team-chat-unread")
def admin_unread(actor=Depends(_inbox_admin), db=Depends(get_db)):
    return {"unread": _total(_incoming(db, "admin"))}


def _pattern(term):
    return "%" + term.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


def _last4(phone):
    digits = re.sub("[^0-9]", "", phone or "")
    return digits[-4:] if len(digits) > 4 else ""


class _RecipientSearch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    q: str = Field(max_length=100)
    offset: int = Field(default=0, ge=0, le=_MAX_ID)


# Register before /admin/team-chat/{student_id}. The existing teamchat section
# grant covers this path. POST keeps phone numbers out of request URLs.
@router.post("/admin/team-chat/recipients")
def recipients(search: _RecipientSearch, actor=Depends(_inbox_admin), db=Depends(get_db)):
    term = search.q.strip()
    numeric = re.fullmatch(r"#?([0-9]{1,10})", term)
    sid = int(numeric[1]) if numeric and 0 < int(numeric[1]) <= _MAX_ID else None
    matches, priority = [], []
    if sid:
        matches.append(Student.id == sid)
        priority.append((Student.id == sid, 0))
    if not term.startswith("#") and len(term) >= 2 and any(c.isalnum() for c in term):
        pattern = _pattern(term)
        matches.extend([User.name.ilike(pattern, escape="!"), Student.batch_name.ilike(pattern, escape="!"),
                        User.user_id == term])
        priority.extend([(User.user_id == term, 1), (func.lower(User.name) == term.lower(), 2)])
        # Accept commonly pasted Indian numbers as well as local numbers.
        # Match phone fragments only after four digits. Do not return logins or full numbers.
        digits = re.sub(r"[ ()+.-]", "", term)
        if re.fullmatch("[0-9]{4,15}", digits):
            number = re.sub(r"^(?:0091|91|0)(?=[0-9]{10}$)", "", digits)
            phone = Student.phone
            for separator in (" ", "-", "(", ")", "."):
                phone = func.replace(phone, separator, "")
            matches.append(phone.endswith(number) if len(number) >= 10 else phone.contains(number))
    if not matches:
        return {"students": [], "has_more": False}
    has_chat = exists().where(TeamMessage.student_id == Student.id).correlate(Student)
    rows = (db.query(Student.id, User.name, Student.class_level, Student.class_name, Student.batch_name,
                     Student.phone, has_chat.label("has_chat"))
            .select_from(Student).join(User, User.id == Student.user_id)
            .filter(_deliverable(), or_(*matches))
            .order_by(case(*priority, else_=3), User.name, Student.id)
            .offset(search.offset).limit(21).all())
    return {"students": [dict(student_id=r.id, name=r.name or "Student", class_level=_student_cls(r) or "",
                              batch=r.batch_name or "", phone_last4=_last4(r.phone), has_chat=bool(r.has_chat))
                         for r in rows[:20]], "has_more": len(rows) > 20}


@router.get("/admin/team-chat/{student_id}/profile")
def inbox_profile(pair=Depends(_admin), viewer=Depends(get_admin), db=Depends(get_db)):
    """Fetch on demand only. Inbox access never grants directory or credential access."""
    grants = getattr(viewer, "allowed_sections", ())
    if viewer.id != pair.actor_id or (grants is not None and "students" not in grants):
        raise HTTPException(403, "Student directory access required.")
    from models import Batch, StudentBatch
    from admin_routes import _directory_students28
    from subject_identity import catalog
    sid = pair.student_id
    row = (db.query(Student.id, Student.phone, Student.class_level,
                    Student.subjects, Student.batch_name, Student.batch_id,
                    Student.medium, Student.email, Student.class_name,
                    Student.nios_ref, Student.exam_session, Student.exam_stream,
                    Student.source, Student.goal, Student.goal_custom,
                    Student.last_seen, Student.is_verified, Student.blocked,
                    Student.block_reason, Student.blocked_at, Student.created_at,
                    Student.active_batch_id, Student.study_target, Student.exam_date,
                    Student.welcome_sent_at, func.length(Student.photo_b64).label("has_photo"),
                    User.name.label("student_name"), User.user_id.label("student_login"),
                    User.is_active.label("is_active"), Batch.name.label("name"), Batch.session.label("session"))
           .select_from(Student).join(User, User.id == Student.user_id)
           .outerjoin(Batch, Batch.id == Student.batch_id)
           .filter(Student.id == sid, User.role == UserRole.student).first())
    if not row:
        raise HTTPException(404, "Student profile not found.")
    data = _directory_students28(db, [row], catalog(db))[0]
    membership = db.query(StudentBatch.batch_id).filter(StudentBatch.student_id == sid)
    batches = db.query(Batch.id, Batch.name, Batch.session).filter(
        or_(Batch.id == row.batch_id, Batch.id.in_(membership))).order_by(Batch.name, Batch.id)
    data.update(active=bool(row.is_active), created_at=_iso(row.created_at) if row.created_at else None,
                welcome_sent_at=_iso(row.welcome_sent_at) if row.welcome_sent_at else None,
                study_target=row.study_target, exam_date=row.exam_date,
                batches=[dict(id=b.id, name=b.name, session=b.session, primary=b.id == row.batch_id,
                              active=b.id == row.active_batch_id) for b in batches])
    return data



@router.get("/admin/team-chat")
def team_inbox(q: str = Query("", max_length=100), offset: int = Query(0, ge=0, le=_MAX_ID),
               student_id: Optional[int] = Query(None, gt=0, le=_MAX_ID),
               unread_only: bool = False, actor=Depends(_inbox_admin), db=Depends(get_db)):
    # Group on the covering student/id index, then fetch one row per visible
    # student. Neither full message bodies nor student photos are selected.
    incoming = _incoming(db, "admin")
    # Filter before grouping. Opening one inbox notification must never scan
    # the history of every other student, even on older MySQL query planners.
    groups = db.query(TeamMessage.student_id, func.max(TeamMessage.id).label("last_id"))
    if student_id is not None:
        groups = groups.filter(TeamMessage.student_id == student_id)
    if unread_only:
        groups = groups.filter(TeamMessage.student_id.in_(
            incoming.with_entities(TeamMessage.student_id).correlate(None)))
    last = groups.group_by(TeamMessage.student_id).subquery()
    query = (db.query(Student.id, User.name, Student.class_level, Student.class_name, Student.batch_name,
                      last.c.last_id, TeamMessage.sender, TeamMessage.created_at, TeamMessage.preview)
               .select_from(last).join(Student, Student.id == last.c.student_id)
               .join(User, User.id == Student.user_id).join(TeamMessage, TeamMessage.id == last.c.last_id)
               .filter(User.role == UserRole.student))
    term = q.strip()
    if term:
        pattern = _pattern(term)
        where = [col.ilike(pattern, escape="!") for col in (User.name, Student.batch_name, Student.class_level)]
        if re.fullmatch(r"[0-9]{1,10}", term) and int(term) <= _MAX_ID:
            where.append(Student.id == int(term))
        query = query.filter(or_(*where))
    rows = query.order_by(last.c.last_id.desc()).offset(offset).limit(41).all()
    ids = [r.id for r in rows[:40]]
    counts = (dict(incoming.with_entities(TeamMessage.student_id, func.count(TeamMessage.id))
                   .filter(TeamMessage.student_id.in_(ids)).group_by(TeamMessage.student_id).all())
              if ids else {})
    return {"threads": [dict(student_id=r.id, name=r.name or "Student", class_level=_student_cls(r) or "",
                             batch=r.batch_name or "", unread=counts.get(r.id, 0), preview=r.preview,
                             updated_at=_iso(r.created_at), last_id=r.last_id, sender=r.sender)
                        for r in rows[:40]], "has_more": len(rows) > 40, "unread": _total(incoming)}


# Content comes from untrusted clients. The declared MIME type is never used
# for serving. Non-image files always download and no archive is extracted.
_TYPES = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp",
    "gif": "image/gif", "avif": "image/avif", "heic": "image/heic", "heif": "image/heif",
    "pdf": "application/pdf", "txt": "text/plain", "csv": "text/csv", "zip": "application/zip",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "mp3": "audio/mpeg", "m4a": "audio/mp4", "wav": "audio/wav", "ogg": "audio/ogg",
    "mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm",
}
_OFFICE = {"docx": "word/document.xml", "pptx": "ppt/presentation.xml", "xlsx": "xl/workbook.xml"}


def _safe_name(value):
    name = unicodedata.normalize("NFC", value or "").strip()
    if (not name or len(name) > 180 or name.startswith(".") or re.search(r'[\\/:*?"<>|]', name)
            or any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in name)):
        raise HTTPException(422, "Use a simple file name of up to 180 characters.")
    return name


def _archive(ext, raw):
    # Reject oversized central directories before constructing ZipInfo objects.
    if not raw.startswith(b"PK\x03\x04"):
        return False
    end = raw.rfind(b"PK\x05\x06", max(len(raw) - 65557, 0))
    if end < 0 or int.from_bytes(raw[end+12:end+16], "little") > 512 * 1024:
        return False
    try:
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            files = archive.infolist()
            if not files or len(files) > 1000 or sum(f.file_size for f in files) > 64 * 1024 * 1024:
                return False
            if ext in _OFFICE:
                names = set(archive.namelist())
                if "[Content_Types].xml" not in names or _OFFICE[ext] not in names:
                    return False
            regular = 0
            for entry in files:
                path = entry.filename.replace("\\", "/")
                if (entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or path.startswith("/") or ":" in path or ".." in path.split("/")
                        or entry.flag_bits & 1 or (entry.external_attr >> 16) & 0o170000 == 0o120000):
                    return False
                if entry.is_dir():
                    continue
                regular += 1
                if ext == "zip":
                    name = _safe_name(path.split("/")[-1])
                    sub = name.rsplit(".", 1)[-1].lower()
                    if (regular > 128 or sub not in _TYPES or sub in _OFFICE or sub == "zip"
                            or entry.file_size > _LIMIT or not _matches(sub, archive.read(entry))):
                        return False
                elif path.lower().endswith((".exe", ".dll", ".bat", ".cmd", ".js", ".vbs", ".bin", ".com")):
                    return False
            return regular > 0
    except (zipfile.BadZipFile, ValueError, OSError, RuntimeError, EOFError, zlib.error):
        return False


def _matches(ext, raw):
    if not raw:
        return False
    if ext in _OFFICE or ext == "zip":
        return _archive(ext, raw)
    if ext in {"txt", "csv"}:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return False
        return ("\x00" not in text and not text.lstrip().startswith(("<", "#!", "MZ"))
                and not re.search(r"<\s*(?:script|iframe|svg|html|body|object|embed)\b", text, re.I))
    if ext in {"mov", "mp4", "m4a", "avif", "heic", "heif"}:
        if len(raw) < 16 or raw[4:8] != b"ftyp":
            return False
        if ext in {"heic", "heif", "avif"}:
            magic = (b"avif", b"avis") if ext == "avif" else (b"heic", b"heix", b"hevc", b"mif1", b"msf1")
            return any(brand in raw[8:64] for brand in magic)
        return raw[8:12].strip().isalnum()
    return {
        "jpg": raw.startswith(b"\xff\xd8\xff"), "jpeg": raw.startswith(b"\xff\xd8\xff"),
        "png": raw.startswith(b"\x89PNG\r\n\x1a\n"), "gif": raw.startswith((b"GIF87a", b"GIF89a")),
        "webp": raw.startswith(b"RIFF") and raw[8:12] == b"WEBP",
        "pdf": raw.startswith(b"%PDF-"), "webm": raw.startswith(b"\x1aE\xdf\xa3"),
        "mp3": raw.startswith(b"ID3") or len(raw) > 1 and raw[0] == 255 and raw[1] & 224 == 224,
        "wav": raw.startswith(b"RIFF") and raw[8:12] == b"WAVE", "ogg": raw.startswith(b"OggS"),
    }.get(ext, False)


async def _body(request: Request):
    # Authenticate first, then spool only a bounded multipart body, even for
    # chunked uploads. Allow plain form posts for text-only clients.
    is_multi = request.headers.get("content-type", "").lower().startswith("multipart/form-data")
    if not is_multi and not request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded"):
        raise HTTPException(415, "Send a form with text or an attachment.")
    budget = _LIMIT + 128 * 1024 if is_multi else 64 * 1024

    async def chunks():
        remaining = budget
        async for block in request.stream():
            remaining -= len(block)
            if remaining < 0:
                raise MultiPartException("The upload is too large.")
            yield block

    parser = (MultiPartParser(request.headers, chunks(), max_files=4, max_fields=3)
              if is_multi else FormParser(request.headers, chunks()))
    try:
        form = await parser.parse()
    except (MultiPartException, ValueError) as exc:
        raise HTTPException(413, "Use up to 4 files, 15 MB total, with a valid message.") from exc
    try:
        fields = {"client_id", "text", "reply_to_id"}
        if set(form) - fields - {"files"} or any(len(form.getlist(k)) > 1 for k in fields):
            raise HTTPException(422, "Unexpected message fields.")
        yield form
    finally:
        await form.close()


def _attachments(items):
    if len(items) > 4 or not all(isinstance(item, UploadFile) for item in items):
        raise HTTPException(422, "Attach up to 4 files.")
    if sum(item.size or 0 for item in items) > _LIMIT:
        raise HTTPException(413, "Attachments must total 15 MB or less.")
    files = []
    remaining = _LIMIT
    for item in items:
        name = _safe_name(item.filename)
        ext = name.rpartition(".")[2].lower() if "." in name else ""
        raw = item.file.read(remaining + 1)
        remaining -= len(raw)
        if remaining < 0:
            raise HTTPException(413, "Attachments must total 15 MB or less.")
        if not raw:
            raise HTTPException(422, "An attachment is empty.")
        if ext not in _TYPES or not _matches(ext, raw):
            raise HTTPException(415, "Unsupported file type or contents. Use an image, document, media or supported ZIP.")
        files.append((name, _TYPES[ext], raw))
    return files


class TeamActivity(Base):
    """One current snapshot per changed message. No table rewrite for legacy chats."""
    __tablename__ = "mvs_team_activity"
    message_id = Column(Integer, ForeignKey("mvs_team_messages.id", ondelete="CASCADE"), primary_key=True)
    reply_to_id = Column(Integer, ForeignKey("mvs_team_messages.id", ondelete="SET NULL"), nullable=True, index=True)
    student_id = Column(Integer, nullable=False)
    revision = Column(Integer, nullable=False)
    edit_version = Column(Integer, nullable=False, default=0)
    edited_at = Column(DateTime)
    reactions = Column(Text, nullable=False, default="{}")
    __table_args__ = (
        UniqueConstraint("student_id", "revision", name="uq_mvs_team_revision"),
        _CHARSET,
    )


_REACTIONS = ("👍", "❤️", "😂", "😮", "😢", "🙏", "🎉", "👏", "🔥", "✅", "👎", "😊",
              "🙌", "💯", "🤝", "💡", "🤔", "⭐", "😍", "💪", "👌", "😅", "🙁", "🤗")


class _Version(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    edit_version: int = Field(ge=0, le=_MAX_ID)


class _Edit(_Version):
    text: str = Field(max_length=4000)


class _Delete(_Version):
    pass


class _Reaction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    emoji: str = Field(max_length=8)


def _who(pair):
    return f"{pair.role}/{pair.actor_id}"


def _reaction_counts(activity, pair):
    if not activity:
        return []
    votes = json.loads(activity.reactions)
    counts = {}
    for value in votes.values():
        counts[value] = counts.get(value, 0) + 1
    mine = votes.get(_who(pair))
    # Keep other staff anonymous; expose only aggregate counts and the viewer's vote.
    return [{"emoji": value, "count": counts[value], "mine": value == mine}
            for value in _REACTIONS if value in counts]


def _may_edit(row, pair):
    # The team is the shared sender in this inbox. Student edits stay personal.
    return (pair.owner_id is not None and row.sender == pair.role and
            (pair.role == "admin" or row.actor_id == pair.actor_id))


def _may_delete(row, pair):
    return pair.role == "admin" and _may_edit(row, pair)


def _quotes(db, sid, ids):
    # Quote only the current short preview. No stored copy of pre-edit content,
    # no attached bytes, no recursive chain and no references across threads.
    if not ids:
        return {}
    sources = db.query(TeamMessage.id, TeamMessage.sender, TeamMessage.preview,
                       _has_content().label("present")).filter(
        TeamMessage.student_id == sid, TeamMessage.id.in_(ids))
    return {s.id: dict(id=s.id, sender=s.sender, deleted=not s.present,
                       text=(s.preview or "Attachment")[:160] if s.present else _REMOVED)
            for s in sources}


def _messages(db, rows, pair, activity=None, quotes=None):
    if not rows:
        return []
    files = {row.id: [] for row in rows}
    if any(row.file_bytes for row in rows):
        for f in db.query(TeamFile).filter(TeamFile.message_id.in_(list(files))).order_by(TeamFile.id):
            files[f.message_id].append(dict(id=f.id, name=f.name, mime=f.mime, size=f.size))
    if activity is None:
        activity = {r.message_id: r for r in db.query(TeamActivity).filter(
            TeamActivity.student_id == pair.student_id, TeamActivity.message_id.in_(list(files)))}
    if quotes is None:
        quotes = _quotes(db, pair.student_id, {a.reply_to_id for a in activity.values() if a and a.reply_to_id})
    result = []
    for row in rows:
        state = activity.get(row.id)
        deleted = not row.text and not row.file_bytes
        result.append(dict(id=row.id, client_id=row.client_id, sender=row.sender, text=row.text,
                           created_at=_iso(row.created_at), seen=bool(row.seen), files=files[row.id],
                           revision=state.revision if state else 0,
                           edit_version=state.edit_version if state else 0,
                           edited_at=_iso(state.edited_at) if state and state.edited_at else None,
                           deleted=deleted,
                           can_edit=not deleted and _may_edit(row, pair),
                           can_delete=not deleted and _may_delete(row, pair),
                           reply_to=quotes.get(state.reply_to_id) if state else None,
                           reactions=_reaction_counts(state, pair)))
    return result


def _next_revision(db, sid):
    last = (db.query(func.max(TeamActivity.revision)).filter(TeamActivity.student_id == sid).scalar() or 0)
    return last + 1


def _remove_contents(db, row, state):
    # Explicitly remove chunks even on legacy SQLite installations that don't
    # enforce foreign-key cascades. All writes share the message transaction.
    file_ids = [f.id for f in db.query(TeamFile.id).filter_by(message_id=row.id)]
    if file_ids:
        db.query(TeamChunk).filter(TeamChunk.file_id.in_(file_ids)).delete(synchronize_session=False)
        db.query(TeamFile).filter(TeamFile.id.in_(file_ids)).delete(synchronize_session=False)
    row.text = ""
    row.file_bytes = 0
    row.preview = _REMOVED
    state.reply_to_id = None
    state.reactions = "{}"
    state.edited_at = None
    state.edit_version += 1


def _update_message(db, pair, mid, action):
    if not 0 < mid <= _MAX_ID:
        raise HTTPException(404, "Message not found.")
    sid = pair.student_id
    if isinstance(action, _Edit):
        value = action.text.strip()
        if not value or "\x00" in value:
            raise HTTPException(422, "Enter a message of up to 4,000 characters.")
    elif isinstance(action, _Reaction):
        value = action.emoji
        if value and value not in _REACTIONS:
            raise HTTPException(422, "Choose an available reaction.")
    _lock_writer(db, pair)
    row = db.query(TeamMessage).filter_by(student_id=sid, id=mid).with_for_update().first()
    if row is None:
        raise HTTPException(404, "Message not found.")
    state = db.query(TeamActivity).filter_by(student_id=sid, message_id=mid).with_for_update().first()
    if not state:
        state = TeamActivity(student_id=sid, message_id=mid, reactions="{}", edit_version=0, revision=0)
    changed = False
    if isinstance(action, _Delete):
        if not _may_delete(row, pair):
            raise HTTPException(403, "Only outgoing team messages can be deleted.")
        # An identical retry after the first commit must not advance the cursor again.
        if row.text or row.file_bytes:
            if action.edit_version != state.edit_version:
                raise HTTPException(409, "This message has changed. Check it again before deleting.")
            _remove_contents(db, row, state)
            changed = True
    elif not row.text and not row.file_bytes:
        raise HTTPException(409, _REMOVED)
    elif isinstance(action, _Edit):
        if not _may_edit(row, pair):
            raise HTTPException(403, "You can only edit outgoing messages.")
        # A retry after a lost response is safe. Never clobber a newer draft from another device.
        if action.edit_version != state.edit_version and row.text != value:
            raise HTTPException(409, "This message has changed. Reopen it before editing.")
        if row.text != value:
            row.text = value
            row.preview = " ".join(value.split())[:160]
            state.edited_at = datetime.now(timezone.utc).replace(tzinfo=None)
            state.edit_version += 1
            changed = True
            # Keep the original fingerprint, message time, read receipts, links to
            # attachments and client ID. Retrying a send cannot undo an edit.
    else:
        votes = json.loads(state.reactions)
        key = _who(pair)
        if votes.get(key, "") != value:
            if value:
                votes[key] = value
            else:
                votes.pop(key, None)
            state.reactions = json.dumps(votes, ensure_ascii=True, separators=(",", ":"))
            changed = True
    if changed:
        state.revision = _next_revision(db, sid)
        db.add(state)
        db.flush()
    result = _messages(db, [row], pair, {mid: state})[0]
    author_id = row.actor_id
    db.commit()
    if changed and pair.role == "admin" and isinstance(action, (_Edit, _Delete)):
        _audit.info("team_chat action=%s message=%d actor=%d author=%d version=%d",
                    "delete" if isinstance(action, _Delete) else "edit",
                    mid, pair.actor_id, author_id, result["edit_version"])
    return result


def _lock_writer(db, pair):
    sid, actor_id, sender = pair.student_id, pair.actor_id, pair.role
    # On SQLite FOR UPDATE is a no-op. Acquire its writer slot before reading
    # the next revision, including on older pysqlite transaction modes.
    if db.get_bind().dialect.name == "sqlite":
        db.query(TeamMessage).filter(TeamMessage.id == -1).update(
            {TeamMessage.seen: TeamMessage.seen}, synchronize_session=False)

    # Serialize writers in a single conversation before assigning IDs. Without
    # this, a larger upload could commit *after* the next ID from the same chat
    # and be missed by a reader polling with ?after=. Acquire this lock before
    # the first snapshot read so quotas and retries see the preceding commit.
    profile = (db.query(Student.user_id, Student.blocked)
               .filter(Student.id == sid)
               .with_for_update().first())
    if not profile:
        raise HTTPException(404, "Support conversation not found.")
    # Check permissions again after potentially slow network uploads.
    account = (db.query(User.role, User.is_active, User.allowed_sections)
               .filter(User.id == actor_id).with_for_update(read=True).first())
    if not account or not account.is_active:
        raise HTTPException(403, "This account is unavailable.")
    if sender == "admin":
        if not _can_reply(account):
            raise HTTPException(403, "This conversation is unavailable.")
        # The first nonlocking read must follow the profile lock on InnoDB.
        duplicate = db.query(Student.id).filter(Student.user_id == profile.user_id,
                                               Student.id != sid).first()
        if (not pair.owner_id or pair.owner_id != profile.user_id or profile.blocked
                or duplicate or not db.query(User.id).filter(
                    User.id == pair.owner_id, User.role == UserRole.student, User.is_active.is_(True)
                ).with_for_update(read=True).first()):
            raise HTTPException(409, "This student is no longer available. Search again before sending.")
    elif account.role != UserRole.student or profile.blocked or profile.user_id != actor_id:
        raise HTTPException(403, "This account is unavailable.")
    return profile


def _send(db, pair, form):
    sid, sender, actor_id = pair.student_id, pair.role, pair.actor_id
    client_id, body = form.get("client_id"), form.get("text", "")
    if not isinstance(client_id, str) or not re.fullmatch("[A-Za-z0-9_-]{8,64}", client_id):
        raise HTTPException(422, "A message reference is required.")
    if not isinstance(body, str) or "\x00" in body or len(body) > 4000:
        raise HTTPException(422, "Use up to 4,000 characters.")
    text = body.strip()
    files = _attachments(form.getlist("files"))
    if not text and not files:
        raise HTTPException(422, "Type a message or attach a file.")
    # Preserve the exact legacy fingerprint for sends without a quote.
    parts = [text, [(name, sha256(raw).hexdigest()) for name, _, raw in files]]
    reply_id = form.get("reply_to_id")
    if reply_id is not None:
        if (not isinstance(reply_id, str) or not re.fullmatch("[1-9][0-9]{0,9}", reply_id)
                or int(reply_id) > _MAX_ID):
            raise HTTPException(422, "Invalid reply reference.")
        reply_id = int(reply_id)
        parts.append(reply_id)
    fingerprint = sha256(json.dumps(parts, ensure_ascii=True).encode("ascii")).hexdigest()
    identity = dict(student_id=sid, sender=sender, actor_id=actor_id, client_id=client_id)
    duplicate = db.query(TeamMessage).filter_by(**identity)

    def existing(row):
        if not row or row.client_id != client_id or row.fingerprint != fingerprint:
            raise HTTPException(409, "This message reference has already been used.")
        return _messages(db, [row], pair)[0]

    profile = _lock_writer(db, pair)
    prior = duplicate.first()
    if prior is not None:
        return existing(prior)
    quotes = _quotes(db, sid, [reply_id] if reply_id else [])
    if reply_id and (reply_id not in quotes or quotes[reply_id]["deleted"]):
        raise HTTPException(422, "This message is unavailable. Remove the quote or choose another message.")
    when = datetime.now(timezone.utc).replace(tzinfo=None)
    usage = db.query(TeamMessage).filter_by(student_id=sid, sender=sender)
    if (usage.with_entities(TeamMessage.id).filter(TeamMessage.created_at >= when - timedelta(minutes=1))
            .offset(29).first()):
        raise HTTPException(429, "Please wait a minute before sending another message.")
    total = sum(len(raw) for _, _, raw in files)
    if total:
        previous_bytes = (usage.with_entities(func.sum(TeamMessage.file_bytes))
                          .filter(TeamMessage.created_at >= when - timedelta(hours=24)).scalar() or 0)
        if previous_bytes + total > 4 * _LIMIT:
            raise HTTPException(429, "The 60 MB daily attachment limit was reached. You can still send text.")
    preview = (" ".join(text.split()) if text else files[0][0])[:160]
    row = TeamMessage(**identity, text=text, fingerprint=fingerprint, preview=preview, created_at=when, file_bytes=total)
    db.add(row)
    try:
        db.flush()
        activity = {}
        if reply_id:
            state = TeamActivity(message_id=row.id, student_id=sid, reply_to_id=reply_id,
                                 revision=_next_revision(db, sid))
            db.add(state)
            db.flush()
            activity[row.id] = state
        for index, (name, mime, raw) in enumerate(files):
            file = TeamFile(message_id=row.id, name=name, size=len(raw), mime=mime)
            if db.get_bind().dialect.name == "sqlite":
                # SQLite reuses its highest deleted rowid by default. Four slots
                # per message keep stale URLs from serving the next upload.
                file.id = 4 * (row.id - 1) + 1 + index
            db.add(file)
            db.flush()
            for part, start in enumerate(range(0, len(raw), _CHUNK)):
                # Keep each INSERT below common MySQL packet limits.
                db.add(TeamChunk(file_id=file.id, part=part, data=raw[start:start+_CHUNK]))
                db.flush()
        # Notifications commit with the message. Retries return above. Neither
        # the private text nor attachment names appear in push notifications.
        from models import Notification
        if sender == "admin":
            db.add(Notification(user_id=profile.user_id, title="Message from MVS Team",
                                message="Open support chat to view your message.",
                                notif_type="team_message", link="mvsnav:teamchat"))
        else:
            recipients = db.query(User.id, User.role, User.allowed_sections, User.is_active).filter(
                User.role == UserRole.admin, User.is_active.is_(True))
            for recipient in recipients:
                if _can_reply(recipient):
                    db.add(Notification(user_id=recipient.id, title="New student message",
                                        message="Open Student inbox to read and reply.",
                                        notif_type="team_message", link="mvsnav:%d" % sid))
        result = _messages(db, [row], pair, activity, quotes)[0]
        db.commit()
        return result
    except IntegrityError:
        db.rollback()
        return existing(duplicate.first())


# Preview enrichment is opt-in by message ID. Neither sending nor paging a
# private thread performs network I/O. Recheck membership even on cache hits.
# Kept in sync with chatLinks in the mobile/desktop client. Only select URLs
# literally present in the stored message, never a URL supplied by a caller.
_CHAT_LINK = re.compile(
    r"""(?<![\w@/+.\\-])(?:https?://|www\.|(?:[a-z0-9][a-z0-9-]{0,62}\.)+"""
    r"""(?:com|org|in|edu|net|gov|co|me|be|io|app|dev|ai|tv|info|ly|link|page|online|live|gl|gg|us|uk)(?=[/?#\s),;!:'"।\]>}]|[.](?!\w)|$))"""
    r"""[^\s<>"\x00-\x1f\x7f\\`\u200b\u202a-\u202e\u2066-\u2069]*""", re.I)
_SENSITIVE_KEY = re.compile(
    r"token|passw|secret|signature|auth|session|credential|^key$|^sig$|api[_-]?key|^code$|^otp$|^jwt$|^x-amz-", re.I)
_TRAIL = ".,;:!?'»…।’”"
_CLOSERS = {")": "(", "]": "[", "}": "{"}


def _message_links(text):
    urls = []
    for match in _CHAT_LINK.finditer(text or ""):
        raw = match.group().rstrip(_TRAIL)
        while raw and raw[-1] in _CLOSERS and raw.count(raw[-1]) > raw.count(_CLOSERS[raw[-1]]):
            raw = raw[:-1].rstrip(_TRAIL)
        url = raw if re.match(r"https?://", raw, re.I) else "https://" + raw
        try:
            parsed = urlsplit(url)
            if (not parsed.hostname or parsed.username is not None or len(url) > 2048
                    or parsed.port not in (None, 80, 443) or url in urls):
                continue
            if any(_SENSITIVE_KEY.search(k) for k, _ in parse_qsl(parsed.query, keep_blank_values=True)):
                continue
            if re.search(r"/(?:logout|unsubscribe|reset[-_]?password|activate|verify|confirm)(?:/|$)", parsed.path, re.I):
                continue
        except ValueError:
            continue
        urls.append(url)
        if len(urls) == 3:
            break
    return urls


# A slow page must not hold a database connection, monopolize application
# workers or create an unbounded queue. Apply the same budget to both readers.
_preview_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="chat-preview")
_preview_lock = RLock()
_preview_cache = OrderedDict()
_preview_budget = OrderedDict()
_preview_work = {}


def _start_preview(sid, url):
    # Cache only within a conversation. Never store message contents or log URLs.
    key = (sid, sha256(url.encode("utf-8")).digest())
    now = monotonic()
    with _preview_lock:
        cached = _preview_cache.get(key)
        if cached and cached[0] > now:
            _preview_cache.move_to_end(key)
            return cached[1]
        if key in _preview_work:
            return _preview_work[key]
        if len(_preview_work) >= 8:
            return {}
        start, count = _preview_budget.get(sid, (now, 0))
        if now-start >= 60:
            start, count = now, 0
        if count >= 24:
            return {}
        _preview_budget[sid] = (start, count+1)
        _preview_budget.move_to_end(sid)
        if len(_preview_budget) > 2048:
            _preview_budget.popitem(last=False)

        def done(f):
            try:
                info = f.result() or {}
            except Exception:
                info = {}
            with _preview_lock:
                _preview_work.pop(key, None)
                _preview_cache[key] = (monotonic() + (900 if info else 90), info)
                _preview_cache.move_to_end(key)
                if len(_preview_cache) > 120:
                    _preview_cache.popitem(last=False)

        future = _preview_pool.submit(team_link_preview.preview, url)
        _preview_work[key] = future
        future.add_done_callback(done)
        return future


async def _link_cards(sid, urls):
    values = [_start_preview(sid, url) for url in urls]
    pending = [asyncio.wrap_future(v) for v in values if not isinstance(v, dict)]
    if pending:
        for f in pending:
            f.add_done_callback(lambda r: None if r.cancelled() else r.exception())
        await asyncio.wait(pending, timeout=4.8)
    cards = []
    for url, value in zip(urls, values):
        if not isinstance(value, dict):
            if not value.done() or value.cancelled() or value.exception() is not None:
                continue
            value = value.result()
        if not isinstance(value, dict) or not value:
            continue
        cards.append(dict(url=url, title=value.get("title", ""), image=value.get("image", ""),
                          is_video=bool(value.get("is_video"))))
    return {"previews": cards}


def _assist_snapshot(db, pair, mid, version):
    # Recheck access and the selected revision before and after a possible
    # provider call. This operation does not write, lock or mark anything read.
    if pair.role != "admin":
        raise HTTPException(403, "Student inbox access required.")
    account = (db.query(User.role, User.is_active, User.allowed_sections)
               .filter(User.id == pair.actor_id).first())
    if not account or not _can_reply(account):
        raise HTTPException(403, "Student inbox access required.")
    thread = _admin(pair.student_id, pair.actor_id, db)
    if not thread.owner_id or thread.owner_id != pair.owner_id:
        raise HTTPException(409, "This conversation is unavailable.")
    if not 0 < mid <= _MAX_ID:
        raise HTTPException(404, "Message not found.")
    row = (db.query(TeamMessage.sender, TeamMessage.text, TeamMessage.file_bytes, TeamActivity.edit_version)
           .select_from(TeamMessage).outerjoin(TeamActivity, and_(
               TeamActivity.message_id == TeamMessage.id, TeamActivity.student_id == pair.student_id))
           .filter(TeamMessage.id == mid, TeamMessage.student_id == pair.student_id).first())
    if not row:
        raise HTTPException(404, "Message not found.")
    if (not row.text and not row.file_bytes) or version != (row.edit_version or 0):
        raise HTTPException(409, "The message changed. Check the latest version first.")
    return row.sender, row.text, bool(row.file_bytes)


def _centre_help(text, drafts):
    # A request about a closed study centre must take precedence over the
    # generic PCP reply, which would direct the learner back to that centre.
    q = drafts._keytext(text)
    if not (re.search(r"\bpcp\b|पीसीपी|study cent(?:er|re)|स्टडी सेंटर|अध्ययन कें?द्र|अध्ययन केन्द्र", q)
            and re.search(r"\b(?:closed|shut|band|bandh)\b|बंद|बन्द", q)):
        return None
    lang = "hi" if drafts._HINDI.search(q) else "mix" if drafts._ROMAN.search(q) else "en"
    suggestions = {
        "mix": ("Aap pehle SDMIS mein Locate Study Centre par apna centre code aur address mila lijiye. "
                "Agar centre band hai, toh dobara jaane se pehle NIOS Regional Centre se poochhiye ki "
                "aapke batch ki PCP classes ab kahaan aur kab hongi. Yahan ID card ki photo bhejne ki zaroorat nahi hai."),
        "hi": ("पहले SDMIS में Locate Study Centre पर अपने केंद्र का कोड और पता मिला लीजिए। अगर केंद्र बंद है, "
               "तो दोबारा जाने से पहले NIOS के क्षेत्रीय केंद्र से पूछिए कि आपके बैच की PCP कक्षाएँ अब कहाँ और "
               "कब होंगी। यहाँ पहचान पत्र की फ़ोटो भेजने की ज़रूरत नहीं है।"),
        "en": ("Check the centre code and address under Locate Study Centre in SDMIS. If the centre is closed, "
               "ask your NIOS Regional Centre to confirm the current PCP venue and dates for your batch before "
               "travelling again. You don’t need to share your ID card here."),
    }
    return dict(text=suggestions[lang], source="local", kind="guide", language=lang,
                topic_id="study_centre_closed")


def _assist(db, pair, mid, version):
    import doubt_drafts as drafts

    before = _assist_snapshot(db, pair, mid, version)
    db.rollback()
    sender, original, media = before
    # No profile, history, reply, filename or attachment data goes into a prompt.
    text = drafts._scrub(_CHAT_LINK.sub("[link]", original), 4000)
    fingerprint = sha256(json.dumps(["team-chat", pair.student_id, mid, version, sender, text, media],
                                    ensure_ascii=True).encode()).digest()
    if sender == "admin":
        mode = "rewrite"
        if not original:
            raise HTTPException(422, "Add a caption first to improve the wording.")
        lang = "hi" if drafts._HINDI.search(original) else "mix" if drafts._ROMAN.search(original.lower()) else "en"
        cleaned = re.sub(r"[ \t]+$", "", original, flags=re.M).strip()
        if text == original and len(cleaned) < 4000 and cleaned[-1:].isalpha():
            cleaned += "।" if lang == "hi" else "."
        result = dict(text=cleaned, source="local", language=lang, kind="rewrite")
        # Never replace a private value with a redaction marker in an outgoing draft.
        if text == original and len(text) <= 1600:
            result = drafts._model_draft({"text": text}, fingerprint, "admin", pair.actor_id,
                                         "rewrite", lang, result)
    else:
        mode = "reply"
        context = dict(subject="", topic="", question=text, media=media, recent=[])
        result = _centre_help(text, drafts) or drafts._draft(context, fingerprint, "admin", pair.actor_id, "natural")
    if _assist_snapshot(db, pair, mid, version) != before:
        raise HTTPException(409, "The message changed. Check the latest version first.")
    return dict(result, mode=mode, edit_version=version)


def _conversation(path, principal):
    def preview_source(message_id: int, pair=Depends(principal), db=Depends(get_db)):
        sid = pair.student_id
        if not 0 < message_id <= _MAX_ID:
            raise HTTPException(404, "Message not found.")
        message = db.query(TeamMessage.text).filter(
            TeamMessage.id == message_id, TeamMessage.student_id == sid, _has_content()).first()
        if not message:
            raise HTTPException(404, "Message not found.")
        text = message[0]
        db.rollback()
        return sid, _message_links(text)

    @router.get(path + "/previews/{message_id}")
    async def previews(message_id: int, source=Depends(preview_source),
                       pair=Depends(principal), db=Depends(get_db)):
        cards = await _link_cards(*source)
        # A slow fetch must not restore a deleted or edited link.
        if cards["previews"]:
            current = await run_in_threadpool(preview_source, message_id, pair, db)
            if current != source:
                return {"previews": []}
        return cards

    @router.get(path)
    def history(after: Optional[int] = Query(None, ge=0, le=_MAX_ID),
                before: Optional[int] = Query(None, gt=0, le=_MAX_ID),
                since: Optional[int] = Query(None, ge=0, le=_MAX_ID),
                pair=Depends(principal), db=Depends(get_db)):
        if after is not None and before is not None:
            raise HTTPException(422, "Choose after or before.")
        if since is not None and after is None:
            raise HTTPException(422, "Include after when requesting changes.")
        sid, role = pair.student_id, pair.role
        # Read an upper bound first. On READ COMMITTED a concurrent change can
        # be seen twice, but can never be skipped between history and polling.
        receipts = (db.query(func.max(TeamMessage.id))
                    .filter_by(student_id=sid, sender=role, seen=True).scalar_subquery())
        latest, cursor = db.query(receipts, func.max(TeamActivity.revision)).filter(
            TeamActivity.student_id == sid).one()
        cursor = cursor or 0
        thread = (db.query(TeamMessage, TeamActivity)
                  .outerjoin(TeamActivity, and_(TeamActivity.message_id == TeamMessage.id,
                                                TeamActivity.student_id == sid))
                  .filter(TeamMessage.student_id == sid))
        if after is not None:
            page = thread.filter(TeamMessage.id > after).order_by(TeamMessage.id)
        else:
            page = thread.filter(TeamMessage.id < before) if before is not None else thread
            page = page.order_by(TeamMessage.id.desc())
        rows = page.limit(51).all()
        changes = []
        if since is not None and since < cursor and after:
            changes = (db.query(TeamMessage, TeamActivity).select_from(TeamActivity)
                       .join(TeamMessage, TeamMessage.id == TeamActivity.message_id)
                       .filter(TeamActivity.student_id == sid, TeamMessage.student_id == sid,
                               TeamActivity.revision > since, TeamActivity.revision <= cursor,
                               TeamActivity.message_id <= after)
                       .order_by(TeamActivity.revision).limit(51).all())
        if len(changes) > 50:
            cursor = changes[49][1].revision
        # One batched attachment lookup even when edits and new messages coexist.
        batch = rows[:50] + changes[:50]
        rendered = _messages(db, [m for m, _ in batch], pair, {m.id: a for m, a in batch})
        n = min(50, len(rows))
        messages = rendered[:n]
        if after is None:
            messages.reverse()
        result = {"messages": messages, "has_more": len(rows) > 50, "seen_through": latest or 0,
                  "cursor": cursor, "changes": rendered[n:], "changes_more": len(changes) > 50}
        if role == "admin":
            result["can_send"] = pair.owner_id is not None
        return result

    def prepare(pair=Depends(principal), db=Depends(get_db)):
        # Authentication is a read only step. Release the connection and its
        # transaction snapshot before waiting for the client's upload.
        if pair.owner_id is None:
            raise HTTPException(409, "This conversation is read-only. The student is unavailable.")
        db.rollback()
        return pair

    @router.post(path)
    def send(pair=Depends(prepare), form=Depends(_body), db=Depends(get_db)):
        return _send(db, pair, form)

    @router.post(path + "/messages/{message_id}/edit")
    def edit(message_id: int, body: _Edit, pair=Depends(prepare), db=Depends(get_db)):
        return _update_message(db, pair, message_id, body)

    if principal is _admin:
        @router.post(path + "/messages/{message_id}/delete")
        def delete_for_everyone(message_id: int, body: _Delete, pair=Depends(prepare), db=Depends(get_db)):
            return _update_message(db, pair, message_id, body)

        @router.post(path + "/messages/{message_id}/assist")
        def assist(message_id: int, body: _Version, pair=Depends(prepare), db=Depends(get_db)):
            return _assist(db, pair, message_id, body.edit_version)

    @router.post(path + "/messages/{message_id}/reaction")
    def react(message_id: int, body: _Reaction, pair=Depends(prepare), db=Depends(get_db)):
        return _update_message(db, pair, message_id, body)

    @router.post(path + "/read")
    def read(through: int = Query(..., gt=0, le=_MAX_ID), pair=Depends(principal), db=Depends(get_db)):
        sid, role = pair.student_id, pair.role
        if not db.query(TeamMessage.id).filter_by(student_id=sid, id=through).first():
            raise HTTPException(422, "Unknown message in conversation.")
        incoming = _incoming(db, role, sid)
        incoming.filter(TeamMessage.id <= through).update({TeamMessage.seen: True}, synchronize_session=False)
        db.commit()
        return {"unread": _total(incoming)}

    @router.get(path + "/files/{file_id}")
    def download(file_id: int, pair=Depends(principal), db=Depends(get_db)):
        if not 0 < file_id <= _MAX_ID:
            raise HTTPException(404, "Attachment not found.")
        file = (db.query(TeamFile).join(TeamMessage, TeamMessage.id == TeamFile.message_id)
                .filter(TeamMessage.student_id == pair.student_id, TeamMessage.file_bytes > 0,
                        TeamFile.id == file_id).first())
        if file is None:
            raise HTTPException(404, "Attachment not found.")
        parts = (db.query(TeamChunk.data).filter_by(file_id=file.id)
                 .order_by(TeamChunk.part).yield_per(1))
        raw = b"".join(part.data for part in parts)
        if not raw or len(raw) != file.size:
            raise HTTPException(503, "The attachment could not be read.")
        return Response(raw, media_type=file.mime, headers={
            **_PRIVATE,
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(file.name, safe=""),
            "Content-Security-Policy": "sandbox; default-src 'none'",
        })


_conversation("/student/team-chat", _student)
_conversation("/admin/team-chat/{student_id}", _admin)
