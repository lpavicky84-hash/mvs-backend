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
import re
from typing import Optional
import unicodedata
from urllib.parse import quote
import zipfile
import zlib

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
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
    profile = get_student_profile(user, db)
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


def _incoming(db, role, sid=None):
    query = db.query(TeamMessage).filter_by(sender="admin" if role == "student" else "student",
                                            seen=False)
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


@router.get("/admin/team-chat")
def team_inbox(q: str = Query("", max_length=100), offset: int = Query(0, ge=0, le=_MAX_ID),
               student_id: Optional[int] = Query(None, gt=0, le=_MAX_ID),
               unread_only: bool = False, actor=Depends(_inbox_admin), db=Depends(get_db)):
    # Group on the covering student/id index, then fetch one row per visible
    # student. Neither full message bodies nor student photos are selected.
    last = (db.query(TeamMessage.student_id, func.max(TeamMessage.id).label("last_id"))
              .group_by(TeamMessage.student_id).subquery())
    incoming = _incoming(db, "admin")
    query = (db.query(Student.id, User.name, Student.class_level, Student.class_name, Student.batch_name,
                      last.c.last_id, TeamMessage.sender, TeamMessage.created_at, TeamMessage.preview)
               .select_from(last).join(Student, Student.id == last.c.student_id)
               .join(User, User.id == Student.user_id).join(TeamMessage, TeamMessage.id == last.c.last_id)
               .filter(User.role == UserRole.student))
    if student_id is not None:
        query = query.filter(Student.id == student_id)
    if unread_only:
        query = query.filter(Student.id.in_(incoming.with_entities(TeamMessage.student_id)))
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

    parser = (MultiPartParser(request.headers, chunks(), max_files=4, max_fields=2)
              if is_multi else FormParser(request.headers, chunks()))
    try:
        form = await parser.parse()
    except (MultiPartException, ValueError) as exc:
        raise HTTPException(413, "Use up to 4 files, 15 MB total, with a valid message.") from exc
    try:
        if set(form) - {"client_id", "text", "files"} or len(form.getlist("text")) > 1 or len(form.getlist("client_id")) > 1:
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


def _messages(db, rows):
    if not rows:
        return []
    files = {row.id: [] for row in rows}
    if any(row.file_bytes for row in rows):
        for f in db.query(TeamFile).filter(TeamFile.message_id.in_(list(files))).order_by(TeamFile.id):
            files[f.message_id].append(dict(id=f.id, name=f.name, mime=f.mime, size=f.size))
    return [dict(id=row.id, client_id=row.client_id, sender=row.sender, text=row.text,
                 created_at=_iso(row.created_at), seen=bool(row.seen), files=files[row.id]) for row in rows]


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
    fingerprint = sha256(json.dumps([text, [(name, sha256(raw).hexdigest()) for name, _, raw in files]],
                                    ensure_ascii=True).encode("ascii")).hexdigest()
    identity = dict(student_id=sid, sender=sender, actor_id=actor_id, client_id=client_id)
    duplicate = db.query(TeamMessage).filter_by(**identity)

    def existing(row):
        if not row or row.client_id != client_id or row.fingerprint != fingerprint:
            raise HTTPException(409, "This message reference has already been used.")
        return _messages(db, [row])[0]

    # Serialize writers in a single conversation before assigning IDs. Without
    # this, a larger upload could commit *after* the next ID from the same chat
    # and be missed by a reader polling with ?after=. Acquire this lock before
    # the first snapshot read so quotas and retries see the preceding commit.
    profile = (db.query(Student.user_id, Student.blocked, _single_profile().label("unique_owner"))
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
        if (not pair.owner_id or pair.owner_id != profile.user_id or profile.blocked
                or not profile.unique_owner or not db.query(User.id).filter(
                    User.id == pair.owner_id, User.role == UserRole.student, User.is_active.is_(True)
                ).with_for_update(read=True).first()):
            raise HTTPException(409, "This student is no longer available. Search again before sending.")
    elif account.role != UserRole.student or profile.blocked or profile.user_id != actor_id:
        raise HTTPException(403, "This account is unavailable.")
    prior = duplicate.first()
    if prior is not None:
        return existing(prior)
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
        for name, mime, raw in files:
            file = TeamFile(message_id=row.id, name=name, size=len(raw), mime=mime)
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
        result = _messages(db, [row])[0]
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


def _conversation(path, principal):
    def preview_source(message_id: int, pair=Depends(principal), db=Depends(get_db)):
        sid = pair.student_id
        if not 0 < message_id <= _MAX_ID:
            raise HTTPException(404, "Message not found.")
        message = db.query(TeamMessage.text).filter(
            TeamMessage.id == message_id, TeamMessage.student_id == sid).first()
        if not message:
            raise HTTPException(404, "Message not found.")
        text = message[0]
        db.rollback()
        return sid, _message_links(text)

    @router.get(path + "/previews/{message_id}")
    async def previews(source=Depends(preview_source)):
        return await _link_cards(*source)

    @router.get(path)
    def history(after: Optional[int] = Query(None, ge=0, le=_MAX_ID),
                before: Optional[int] = Query(None, gt=0, le=_MAX_ID),
                pair=Depends(principal), db=Depends(get_db)):
        if after is not None and before is not None:
            raise HTTPException(422, "Choose after or before.")
        sid, role = pair.student_id, pair.role
        thread = db.query(TeamMessage).filter_by(student_id=sid)
        latest = thread.filter_by(sender=role, seen=True).with_entities(func.max(TeamMessage.id)).scalar()
        if after is not None:
            page = thread.filter(TeamMessage.id > after).order_by(TeamMessage.id)
        else:
            page = thread.filter(TeamMessage.id < before) if before is not None else thread
            page = page.order_by(TeamMessage.id.desc())
        rows = page.limit(51).all()
        messages = _messages(db, rows[:50])
        if after is None:
            messages.reverse()
        result = {"messages": messages, "has_more": len(rows) > 50, "seen_through": latest or 0}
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
                .filter(TeamMessage.student_id == pair.student_id, TeamFile.id == file_id).first())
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
