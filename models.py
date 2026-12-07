from sqlalchemy import (
    Column, Integer, String, Text, Boolean, DateTime,
    ForeignKey, Enum, Date, Time, JSON, Float, UniqueConstraint
)
from sqlalchemy.orm import relationship, validates
from sqlalchemy.sql import func
import re as _re_notif

# ===== Notifications ko EMOJI-FREE rakho (professional look) =====
# Emoji blocks strip karo, par ye PRESERVE karo: ★ ☆ (rating), ₹ (currency),
# → arrows, aur Hindi/Devanagari text. Har notification (chahe kahin se bhi bane)
# yaha se saaf ho jaata hai -> @validates title/message par.
_NOTIF_EMOJI_RE = _re_notif.compile(
    "["
    "\U0001F300-\U0001FAFF"      # pictographs, emoticons, transport, supplemental, extended-A
    "\U0001F000-\U0001F0FF"      # mahjong / dominoes / playing cards
    "\U00002600-\U00002604"      # misc symbols (★ U+2605, ☆ U+2606 ko chhodo)
    "\U00002607-\U000026FF"
    "\U00002700-\U000027BF"      # dingbats (checkmarks, pencils, scissors)
    "\U0001F1E6-\U0001F1FF"      # regional indicator flags
    "\U00002B00-\U00002BFF"      # misc symbols & arrows (colored star etc.)
    "\U0000FE00-\U0000FE0F"      # variation selectors
    "\U0000200D"                 # zero-width joiner (👨‍🏫 jaise combos)
    "\U000020E3"                 # keycap
    "\U00002139"                 # info
    "]", _re_notif.UNICODE)


def _notif_clean(s):
    """Notification title/body se emoji hatao + extra spaces saaf karo."""
    if not s:
        return s
    try:
        t = _NOTIF_EMOJI_RE.sub("", str(s))
        t = _re_notif.sub(r"[ \t]{2,}", " ", t)
        t = _re_notif.sub(r" *\n *", "\n", t)
        return t.strip()
    except Exception:
        return s
try:
    from sqlalchemy.dialects.mysql import MEDIUMTEXT
    _B64TEXT = Text().with_variant(MEDIUMTEXT(), "mysql")   # MySQL TEXT = 64KB limit hota hai
except Exception:
    _B64TEXT = Text()
from database import Base
import enum
from datetime import datetime as _dt, timezone as _tz, timedelta as _td

# =============================================
# IST TIME HELPER (single source of truth)
# Railway ka server + MySQL dono UTC me chalte hain. DB me jo naive datetime
# store hote hain (func.now / datetime.now / datetime.utcnow) woh sab UTC hain.
# Frontend ko bhejte waqt inhe IST (+05:30) offset ke saath ISO string banao —
# taaki "5 baje ka doubt 11 baje" wala bug na aaye. Offset explicitly string me
# hota hai isliye browser ki timezone koi bhi ho, display sahi IST hi rahega.
# =============================================
IST = _tz(_td(hours=5, minutes=30))

def ist_iso(dt):
    """Naive/UTC datetime -> IST offset ISO string ('...T13:54:00+05:30').
    None aaye to None. Pehle se tz-aware ho to bhi IST me convert karta hai."""
    if not dt:
        return None
    try:
        if getattr(dt, "tzinfo", None) is None:
            dt = dt.replace(tzinfo=_tz.utc)
        return dt.astimezone(IST).isoformat()
    except Exception:
        return None

def ist_now():
    """Abhi ka time IST me, as a NAIVE datetime (server UTC ho ya kuch bhi).
    Calendar/boundary logic (today, month_start, week_start, test live time) ke liye
    isko use karo — kabhi date.today()/datetime.now() nahi (wo UTC deta hai Railway par,
    isliye 00:00-05:30 IST window me 'aaj' pichhla din dikhata tha)."""
    return _dt.now(_tz.utc).astimezone(IST).replace(tzinfo=None)

def ist_today():
    """Aaj ki IST date (calendar). date.today() ki jagah har jagah yahi use hota hai."""
    return ist_now().date()

# ===== ENUMS =====
class UserRole(str, enum.Enum):
    admin   = "admin"
    teacher = "teacher"
    student = "student"
    # Production ecosystem roles (content production — NOT academic teachers)
    production_manager = "production_manager"
    editor             = "editor"
    youtuber           = "youtuber"
    graphics           = "graphics"

class ClassStatus(str, enum.Enum):
    pending      = "pending"
    done         = "done"
    rescheduled  = "rescheduled"

class RescheduleStatus(str, enum.Enum):
    pending  = "pending"
    approved = "approved"
    rejected = "rejected"

class DPPType(str, enum.Enum):
    classwise   = "classwise"
    chapterwise = "chapterwise"

class SubjectType(str, enum.Enum):
    live     = "live"
    recorded = "recorded"

class TestStatus(str, enum.Enum):
    upcoming  = "upcoming"
    active    = "active"
    completed = "completed"

class SubmissionStatus(str, enum.Enum):
    submitted      = "submitted"
    late_submitted = "late_submitted"
    missed         = "missed"

class DoubtStatus(str, enum.Enum):
    pending  = "pending"
    resolved = "resolved"

class BatchName(str, enum.Enum):
    lakshya_science  = "Lakshya Science"
    lakshya_commerce = "Lakshya Commerce"
    lakshya_arts     = "Lakshya Arts"
    udaan_10         = "Udaan Class 10"


# =============================================
# BATCH — first-class configurable entity (Phase 3, sub-step 1).
# Parallel to the legacy BatchName enum / StudentProfile.batch string.
# Nothing reads this yet for enrollment; it is additive and safe.
# Rule (spec §9): display name may repeat across batches; the unique
# identifier is `code`, never the display name.
# =============================================
class Batch(Base):
    __tablename__ = "batches"
    id           = Column(Integer, primary_key=True)
    code         = Column(String(48), unique=True, index=True)   # internal slug/code — the real identifier
    name         = Column(String(160))                           # display name (may duplicate across batches)
    type         = Column(String(48), default="")                # Science / Commerce / Arts / Class 10 ... (free)
    # Admission class ("10" / "12"). Admin yahan set karta hai -> student profile-setup ke batch
    # dropdown me ye batch SIRF usi class ko dikhta hai (naam se guess karne ki zaroorat nahi).
    # Khaali/None = auto (naam se guess, backward compatible).
    class_level  = Column(String(5), nullable=True)
    mode         = Column(String(16), default="live")             # live | rec (recorded) | syc (on-demand) — drives student dashboard style
    session      = Column(String(40), default="")                 # e.g. "Oct 2026", "April 2027" — session-wise batches
    description  = Column(String(600), default="")
    status       = Column(String(20), default="live")            # draft | upcoming | live | completed | archived
    active       = Column(Boolean, default=True)
    is_new       = Column(Boolean, default=False)                # "new batch" indicator
    # standalone: batch apna hi timetable/material/DPP dikhaayega, global kabhi inherit nahi karega.
    # None = auto (naam me "Crash" ho to standalone, warna legacy batch global inherit karta hai),
    # True = sirf apna (khaali to khaali), False = purana behaviour (global inherit). New batches -> True.
    standalone   = Column(Boolean, nullable=True)
    # report_mode: is batch ke class reports kaunsa system use karein.
    # "regular" = purana normal class report; "crash" = crash-course report (Day-wise chapters
    # completed multi-select se progress). None/khaali = auto (naam me "Crash" ho to crash).
    report_mode  = Column(String(20), nullable=True)
    sort         = Column(Integer, default=0)                    # display order
    banner_b64   = Column(Text, nullable=True)                   # welcome banner image (base64 / drive url)
    welcome_message = Column(String(1000), default="")           # congrats message shown 1st time student opens the batch
    start_date   = Column(Date, nullable=True)
    end_date     = Column(Date, nullable=True)
    created_at   = Column(DateTime, default=func.now())
    archived_at  = Column(DateTime, nullable=True)


class BatchArchive(Base):
    """A 'generation' created when a batch is RESTARTED (same batch runs a fresh session).
    On restart, all currently-active content (timetable/DPP/tests/material) of the batch is
    stamped with this archive's id (content.archive_gen_id = this.id) so students stop seeing it;
    the batch then starts empty for the new session. Fully reversible (restore sets rows back to
    NULL). student_visible=True turns this archive into an 'Old' card on the student portal."""
    __tablename__ = "batch_archives"
    id             = Column(Integer, primary_key=True)
    batch_id       = Column(Integer, ForeignKey("batches.id"), index=True)
    label          = Column(String(80), default="Old session")   # admin-facing + the Old card title
    note           = Column(String(300), default="")
    student_visible = Column(Boolean, default=False)              # False = hidden (admin-only); True = shows as "Old" card to students
    tagged_old     = Column(Boolean, default=True)                # whether it carries the "Old" tag (admin choice at restart)
    counts_json    = Column(Text, nullable=True)                  # snapshot counts {timetable,dpp,test,material} at restart
    created_by     = Column(Integer, nullable=True)
    created_at     = Column(DateTime, default=func.now())
    restored_at    = Column(DateTime, nullable=True)              # set if admin fully restored it back to active


# Multi-batch enrollment (Phase 3, sub-step 4). A student can belong to many batches.
# batch_id on StudentProfile stays as the "primary" batch for backward compatibility;
# this table is the additive multi-batch layer. Backfilled from batch_id.
class StudentBatch(Base):
    __tablename__ = "student_batches"
    id          = Column(Integer, primary_key=True)
    student_id  = Column(Integer, ForeignKey("student_profiles.id"), index=True)
    batch_id    = Column(Integer, ForeignKey("batches.id"), index=True)
    is_primary  = Column(Boolean, default=False)
    created_at  = Column(DateTime, default=func.now())
    # a student can be in a batch only ONCE — prevents duplicate-row count inflation
    __table_args__ = (UniqueConstraint("student_id", "batch_id", name="uq_student_batch"),)


# Which LIVE subjects belong to which batch (Phase 3). Global timetable entries of a mapped
# subject are shown to that batch's students; batch-specific entries always win. Additive.
class BatchSubject(Base):
    __tablename__ = "batch_subjects"
    id          = Column(Integer, primary_key=True)
    batch_id    = Column(Integer, ForeignKey("batches.id"), index=True)
    subject     = Column(String(120), index=True)

# =============================================
# USER (Teachers, Students, Admins)
# =============================================
class User(Base):
    __tablename__ = "users"

    id         = Column(Integer, primary_key=True, index=True)
    name       = Column(String(120), nullable=False)
    user_id    = Column(String(20), unique=True, nullable=False, index=True)  # e.g. RS001
    password   = Column(String(255), nullable=False)
    role       = Column(Enum(UserRole), nullable=False)
    is_active  = Column(Boolean, default=True)
    # Session handling: legacy single-sid field (ab sirf NON-student roles ke liye store hota hai,
    # par enforce NAHI hota -> teacher/admin/production sab ek saath multiple device pe login kar sakte).
    active_session_token = Column(String(64), nullable=True)
    # STUDENTS ONLY — do slot: {"m": sid_mobile, "d": sid_desktop}. Ek phone + ek computer saath chal
    # sakte hain. Usi type ki nayi device purane ko replace kar deti hai (naya phone -> purana phone out).
    active_sessions = Column(Text, nullable=True)
    # "Logout all devices": bumping this invalidates EVERY existing token for this user (token carries
    # tv=token_version; get_current_user rejects a mismatch). Default 0 -> no effect until first bump.
    token_version = Column(Integer, default=0)
    # v94: restricted sub-admin — NULL = full access (super admin),
    # otherwise JSON list of allowed admin section keys (e.g. ["dashboard","doubts"])
    allowed_sections = Column(JSON, nullable=True)
    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())

    # Relations
    teacher_profile = relationship("TeacherProfile", back_populates="user", uselist=False)
    student_profile = relationship("StudentProfile", back_populates="user", uselist=False)
    notifications   = relationship("Notification", back_populates="user")

# =============================================
# TEACHER PROFILE
# =============================================
from sqlalchemy import Text as _T3
try:
    from sqlalchemy.dialects.mysql import LONGTEXT as _LT3
    _PHOTO = _T3().with_variant(_LT3, "mysql")
except Exception:
    _PHOTO = _T3()

class TeacherProfile(Base):
    __tablename__ = "teacher_profiles"

    id             = Column(Integer, primary_key=True)
    user_id        = Column(Integer, ForeignKey("users.id"), unique=True)
    subjects       = Column(JSON)        # flat ["Physics","Chemistry"]
    subject_classes = Column(JSON)       # [{"subject":"Physics","class":"12"}, ...]
    gender         = Column(String(10), nullable=True)   # male | female
    urgent_enabled = Column(Boolean, default=True)        # admin toggle: show Urgent Video option to this teacher
    phone          = Column(String(15), nullable=True)
    photo_b64      = Column(_PHOTO, nullable=True)
    batch          = Column(String(50))
    reschedule_count_this_month = Column(Integer, default=0)
    reschedule_reset_month = Column(Integer, default=0)  # month number
    plain_password = Column(String(255), nullable=True)  # admin ko current login credentials dikhane ke liye
    payout_passcode = Column(String(255), nullable=True)      # v89: payout section lock (hashed)
    letter_accept_version = Column(Integer, default=0)        # v89: payout gate — LETTER_VERSION se kam ho to re-accept
    passcode_reset_pending = Column(Boolean, default=False)   # v89: admin approval pending
    letter_remark = Column(Text, nullable=True)               # v90: appointment letter pe teacher ka doubt
    letter_remark_status = Column(String(20), nullable=True)  # v90: pending | resolved
    letter_remark_reply = Column(Text, nullable=True)         # v90: admin ka reply
    letter_remark_at = Column(DateTime, nullable=True)        # v90: remark kab aaya
    feature_overrides = Column(Text, nullable=True)           # per-teacher section on/off (JSON {feature_key: bool})

    user    = relationship("User", back_populates="teacher_profile")
    classes = relationship("ClassEntry", back_populates="teacher")
    dpps    = relationship("DPP", back_populates="teacher")
    tests   = relationship("Test", back_populates="teacher")

# =============================================
# STUDENT PROFILE
# =============================================
class StudentProfile(Base):
    __tablename__ = "student_profiles"

    id           = Column(Integer, primary_key=True)
    user_id      = Column(Integer, ForeignKey("users.id"), unique=True)
    phone        = Column(String(15), unique=True)
    batch        = Column(Enum(BatchName))
    batch_name   = Column(String(160), nullable=True)  # free-text batch from app sales sheet
    batch_id     = Column(Integer, ForeignKey("batches.id"), nullable=True)  # Phase 3: link to Batch entity (additive, dual-written)
    active_batch_id = Column(Integer, nullable=True)  # multi-batch: student ka chuna hua "current" batch — SERVER source of truth (har device pe same)
    medium       = Column(String(12), nullable=True)   # Hindi | English
    source       = Column(String(20), default="mvs_app")  # mvs_portal | mvs_app
    welcome_sent_at = Column(DateTime, nullable=True)     # WhatsApp welcome bheja gaya?
    email        = Column(String(160), nullable=True)
    subjects     = Column(JSON)   # ["Physics","Chemistry","Maths"]
    class_name   = Column(String(20))   # e.g. "12A"
    is_verified  = Column(Boolean, default=False)
    plain_password = Column(String(255), nullable=True)  # for phone-lookup onboarding
    class_level  = Column(String(5), nullable=True)      # "10" or "12"
    exam_session = Column(String(30), nullable=True)     # syllabus tracker: chosen exam session
    study_target = Column(String(10), nullable=True)     # syllabus tracker: pass | high
    exam_date    = Column(String(20), nullable=True)     # syllabus tracker: On Demand exam date
    exam_stream  = Column(String(4), nullable=True)      # syllabus tracker: NIOS stream 1 / 2 / 3 / 4
    goal         = Column(String(20), nullable=True)     # jee | neet | other
    goal_custom  = Column(String(120), nullable=True)    # handwritten goal when goal=other
    nios_ref     = Column(String(40), nullable=True)     # NIOS reference/enrollment no. (asked once)
    photo_b64    = Column(_PHOTO, nullable=True)
    active_session_token = Column(String(255), nullable=True)  # Single session
    last_seen    = Column(DateTime, nullable=True)
    session_start= Column(DateTime, nullable=True)
    login_reminder_at = Column(DateTime, nullable=True)   # auto WhatsApp login-reminder bheja gaya?
    created_at   = Column(DateTime, default=func.now())    # registration time (login-reminder anchor)
    # ---- Account deactivation / block (admin can disable login with a reason) ----
    blocked      = Column(Boolean, default=False)          # True = login band (deactivated by admin)
    block_reason = Column(String(500), nullable=True)      # kyun deactivate kiya — login popup me dikhta hai
    blocked_at   = Column(DateTime, nullable=True)         # kab deactivate hua
    blocked_by   = Column(String(120), nullable=True)      # kis admin ne deactivate kiya

    user              = relationship("User", back_populates="student_profile")
    test_submissions  = relationship("TestSubmission", back_populates="student")
    dpp_submissions   = relationship("DPPSubmission", back_populates="student")
    doubts            = relationship("Doubt", back_populates="student")

# =============================================
# TIMETABLE (uploaded by teacher)
# =============================================
class Timetable(Base):
    __tablename__ = "timetables"

    id         = Column(Integer, primary_key=True)
    teacher_id = Column(Integer, ForeignKey("teacher_profiles.id"))
    subject    = Column(String(60))
    class_name = Column(String(20))
    day_of_week = Column(String(15))     # Monday, Tuesday...
    start_time  = Column(Time)
    topic       = Column(String(200))
    is_active   = Column(Boolean, default=True)
    batch_id    = Column(Integer, ForeignKey("batches.id"), nullable=True)  # batch-scoped test (NULL = global/legacy)
    created_at  = Column(DateTime, default=func.now())

    teacher = relationship("TeacherProfile")

# =============================================
# CLASS ENTRY (each class instance)
# =============================================
class ClassEntry(Base):
    __tablename__ = "class_entries"

    id          = Column(Integer, primary_key=True, index=True)
    teacher_id  = Column(Integer, ForeignKey("teacher_profiles.id"))
    subject     = Column(String(60))
    class_name  = Column(String(20))
    topic       = Column(String(200))
    scheduled_date = Column(Date, nullable=False)
    scheduled_time = Column(Time, nullable=False)
    status      = Column(Enum(ClassStatus), default=ClassStatus.pending)
    drive_link  = Column(String(500), nullable=True)   # PDF link
    is_extra    = Column(Boolean, default=False)       # Extra class flag
    created_at  = Column(DateTime, default=func.now())
    updated_at  = Column(DateTime, default=func.now(), onupdate=func.now())

    teacher      = relationship("TeacherProfile", back_populates="classes")
    reschedule   = relationship("RescheduleRequest", back_populates="class_entry", uselist=False)

# =============================================
# RESCHEDULE REQUEST
# =============================================
class RescheduleRequest(Base):
    __tablename__ = "reschedule_requests"

    id             = Column(Integer, primary_key=True)
    class_entry_id = Column(Integer, ForeignKey("class_entries.id"), unique=True)
    tt_entry_id    = Column(Integer, nullable=True)   # v86: timetable_entries wali request (class_entry NULL rehti hai)
    teacher_id     = Column(Integer, ForeignKey("teacher_profiles.id"))
    original_date  = Column(Date)
    original_time  = Column(Time)
    new_date       = Column(Date)
    new_time       = Column(Time)
    reason         = Column(Text)
    status         = Column(Enum(RescheduleStatus), default=RescheduleStatus.pending)
    admin_note     = Column(Text, nullable=True)
    created_at     = Column(DateTime, default=func.now())
    reviewed_at    = Column(DateTime, nullable=True)

    class_entry = relationship("ClassEntry", back_populates="reschedule")
    teacher     = relationship("TeacherProfile")

# =============================================
# DPP
# =============================================
class DPP(Base):
    __tablename__ = "dpps"

    id          = Column(Integer, primary_key=True)
    teacher_id  = Column(Integer, ForeignKey("teacher_profiles.id"))
    subject     = Column(String(60))
    dpp_type    = Column(Enum(DPPType))
    reference   = Column(String(100))   # class name OR chapter name
    drive_link  = Column(String(500))
    is_active   = Column(Boolean, default=True)
    created_at  = Column(DateTime, default=func.now())

    teacher     = relationship("TeacherProfile", back_populates="dpps")
    submissions = relationship("DPPSubmission", back_populates="dpp")

# =============================================
# DPP SUBMISSION (by student)
# =============================================
class DPPSubmission(Base):
    __tablename__ = "dpp_submissions"

    id         = Column(Integer, primary_key=True)
    dpp_id     = Column(Integer, ForeignKey("dpps.id"))
    student_id = Column(Integer, ForeignKey("student_profiles.id"))
    drive_link = Column(String(500))
    submitted_at = Column(DateTime, default=func.now())

    dpp     = relationship("DPP", back_populates="submissions")
    student = relationship("StudentProfile", back_populates="dpp_submissions")

# =============================================
# TEST
# =============================================
class Test(Base):
    __tablename__ = "tests"

    id             = Column(Integer, primary_key=True)
    teacher_id     = Column(Integer, ForeignKey("teacher_profiles.id"))
    subject        = Column(String(60))
    class_name     = Column(String(20))
    test_date      = Column(Date)
    test_time      = Column(Time)
    duration_mins  = Column(Integer)       # e.g. 180
    question_paper_link = Column(String(500), nullable=True)
    status         = Column(Enum(TestStatus), default=TestStatus.upcoming)
    created_at     = Column(DateTime, default=func.now())

    teacher     = relationship("TeacherProfile", back_populates="tests")
    submissions = relationship("TestSubmission", back_populates="test")

# =============================================
# TEST SUBMISSION (by student)
# =============================================
class TestSubmission(Base):
    __tablename__ = "test_submissions"

    id           = Column(Integer, primary_key=True)
    test_id      = Column(Integer, ForeignKey("tests.id"))
    student_id   = Column(Integer, ForeignKey("student_profiles.id"))
    drive_link   = Column(String(500))
    status       = Column(Enum(SubmissionStatus))
    submitted_at = Column(DateTime, default=func.now())

    test    = relationship("Test", back_populates="submissions")
    student = relationship("StudentProfile", back_populates="test_submissions")

# =============================================
# DOUBT
# =============================================
from sqlalchemy import Text as _T2
try:
    from sqlalchemy.dialects.mysql import LONGTEXT as _LT2
    _IMGTEXT = _T2().with_variant(_LT2, "mysql")
except Exception:
    _IMGTEXT = _T2()

# Bade file/PDF payloads ke liye — MySQL TEXT sirf 64KB hota hai, LONGTEXT chahiye
# (warna "Data too long for column" 500 aata hai). SQLite pe TEXT hi rehta hai.
try:
    from sqlalchemy.dialects.mysql import LONGTEXT as _LT3
    _FILETEXT = Text().with_variant(_LT3, "mysql")
except Exception:
    _FILETEXT = Text()

class Doubt(Base):
    __tablename__ = "doubts"

    id          = Column(Integer, primary_key=True)
    student_id  = Column(Integer, ForeignKey("student_profiles.id"))
    teacher_id  = Column(Integer, ForeignKey("teacher_profiles.id"))
    subject     = Column(String(60))
    topic       = Column(Text)
    question    = Column(Text)
    image_link  = Column(String(500), nullable=True)
    image_b64   = Column(_IMGTEXT, nullable=True)   # direct-uploaded doubt image
    answer      = Column(Text, nullable=True)
    answer_image_link = Column(String(500), nullable=True)
    attach_mime = Column(String(100), nullable=True)   # mime of the uploaded attachment (image/pdf/any)
    attach_name = Column(String(255), nullable=True)   # original filename
    audio_b64   = Column(_IMGTEXT, nullable=True)      # student's voice note (webm)
    answer_audio_b64 = Column(_IMGTEXT, nullable=True) # teacher's voice answer (webm)
    answer_attach_b64  = Column(_IMGTEXT, nullable=True)  # teacher's answer attachment
    answer_attach_mime = Column(String(100), nullable=True)
    answer_attach_name = Column(String(255), nullable=True)
    status      = Column(Enum(DoubtStatus), default=DoubtStatus.pending)
    created_at  = Column(DateTime, default=func.now())
    resolved_at = Column(DateTime, nullable=True)
    # Forward-only on-time/late: resolve ke waqt ka SLA (ghante) yahan snapshot hota hai.
    # Admin baad me SLA badle to purane resolved doubts ka on-time/late status nahi badlta.
    sla_snapshot = Column(Float, nullable=True)
    # v93: doubt reassignment — teacher jisko answer nahi aata, woh doubt
    # kisi doosre teacher ya admin ko assign kar sakta hai. Assigner ki
    # taraf se doubt "resolved" maana jata hai; naya owner responsible.
    assigned_by_teacher_id = Column(Integer, nullable=True)   # jis teacher ne assign kiya
    assigned_by_name       = Column(String(160), nullable=True)
    assigned_at            = Column(DateTime, nullable=True)
    assigned_to_admin      = Column(Boolean, default=False)   # admin (MVS Foundation) ke paas

    student = relationship("StudentProfile", back_populates="doubts")
    teacher = relationship("TeacherProfile")


class DoubtResponse(Base):
    """v93: doubt thread — teacher / student / admin teeno likh sakte hain.
    Admin ka response MVS Foundation branding ke saath jata hai."""
    __tablename__ = "doubt_responses"

    id          = Column(Integer, primary_key=True)
    doubt_id    = Column(Integer, ForeignKey("doubts.id"), index=True)
    role        = Column(String(20))          # teacher | student | admin
    author_name = Column(String(160))
    author_teacher_id = Column(Integer, nullable=True)  # role=teacher ho to
    body        = Column(Text)
    attach_key  = Column(Text, nullable=True)          # optional attached image/file (R2 key or base64)
    attach_mime = Column(String(100), nullable=True)
    attach_name = Column(String(255), nullable=True)
    created_at  = Column(DateTime, default=func.now())

# =============================================
# NOTIFICATION
# =============================================
class DppPack(Base):
    """Teacher ka DPP — created (editor se) ya uploaded (2 PDFs).
    Timetable-connected: subject -> chapter -> part."""
    __tablename__ = "dpp_packs"

    id          = Column(Integer, primary_key=True)
    teacher_id  = Column(Integer, ForeignKey("teacher_profiles.id"))
    subject     = Column(String(120))
    class_name  = Column(String(50), default="")
    chapter     = Column(String(250), default="")
    part        = Column(String(120), default="")
    title       = Column(String(250))
    medium      = Column(String(20), default="English")   # English / Hindi / Bilingual
    source      = Column(String(10), default="created")   # created | uploaded
    questions   = Column(JSON, default=list)              # created DPP ke Q+A
    q_pdf       = Column(_FILETEXT)  # base64 — questions paper (no answers)
    s_pdf       = Column(_FILETEXT)  # base64 — solutions paper (with answers)
    batch_id    = Column(Integer, ForeignKey("batches.id"), nullable=True)  # batch-scoped DPP (NULL = global/legacy)
    archive_gen_id = Column(Integer, nullable=True, index=True)  # Batch Restart: NULL = active; set = archived generation
    copy_group  = Column(String(40), nullable=True)  # fresh copy ko alag card (NULL = purani sig-based grouping)
    arrange     = Column(String(10), nullable=True)  # NULL/auto = type-wise auto arrange; manual = teacher ka order
    created_at  = Column(DateTime, default=func.now())


class StudentDownload(Base):
    """Student ne app/portal se jo bhi PDF download kiya uski history — Downloads section
    me dikhti hai (re-download + share). File dobara store nahi hoti; kind+ref_id se original
    endpoint se wapas laayi jaati hai. (student, kind, ref_id, sub_kind) pe ek hi row (upsert)."""
    __tablename__ = "student_downloads"

    id          = Column(Integer, primary_key=True)
    student_id  = Column(Integer, ForeignKey("student_profiles.id"), index=True)
    kind        = Column(String(20))                 # material | lecture_notes | lecture_dpp | dpp
    ref_id      = Column(Integer)                     # material/lecture/dpp id
    sub_kind    = Column(String(16), nullable=True)   # dpp: q/s + medium, etc.
    title       = Column(String(300))
    filename    = Column(String(250))
    created_at  = Column(DateTime, default=func.now(), index=True)
    updated_at  = Column(DateTime, default=func.now(), onupdate=func.now(), index=True)


class AppVideo(Base):
    """Admin-managed video content (App Tutorial / Live Classes) — YouTube link.
    Thumbnail YouTube se auto (video_id se), title admin manual deta hai (fetch nahi hota).
    section='tutorial' (App Tutorial) ya 'live' (Live Classes). Link na ho to app/portal pe
    us section pe 'SOON' dikhta hai; link aate hi 'NEW' (seen-set se per-student clear)."""
    __tablename__ = "app_videos"

    id          = Column(Integer, primary_key=True)
    section     = Column(String(20), default="tutorial", index=True)  # tutorial | live
    title       = Column(String(300))
    youtube_url = Column(String(500))
    video_id    = Column(String(32), nullable=True)   # YouTube video id -> thumbnail
    sort_order  = Column(Integer, default=0)
    active      = Column(Boolean, default=True, index=True)
    created_by  = Column(Integer, nullable=True)
    created_at  = Column(DateTime, default=func.now(), index=True)
    updated_at  = Column(DateTime, default=func.now(), onupdate=func.now())


class DppAnswer(Base):
    """Student ka submitted DPP — checked + remarks flow (no marks)."""
    __tablename__ = "dpp_answers"

    id           = Column(Integer, primary_key=True)
    pack_id      = Column(Integer, ForeignKey("dpp_packs.id"))
    student_id   = Column(Integer, ForeignKey("student_profiles.id"))
    answer_b64   = Column(_FILETEXT)
    filename     = Column(String(250), default="dpp-answer.pdf")
    status       = Column(String(12), default="submitted")   # submitted | checked
    remarks      = Column(Text, default="")
    checked_by   = Column(String(120), default="")
    allow_resubmit = Column(Boolean, default=False)  # teacher ne re-submit on kiya ho
    submitted_at = Column(DateTime, default=func.now())
    checked_at   = Column(DateTime)


# =============================================
# VIDEO TASK MANAGER (production tasks for YouTube channels)
# =============================================
class VideoChannel(Base):
    __tablename__ = "video_channels"

    id         = Column(Integer, primary_key=True)
    name       = Column(String(160), unique=True)
    active     = Column(Boolean, default=True)
    created_at = Column(DateTime, default=func.now())


class VideoType(Base):
    """Video ka type (Short / Long / One Shot / Strategy ...). Admin naye add kar sakta hai."""
    __tablename__ = "video_types"

    id         = Column(Integer, primary_key=True)
    name       = Column(String(120), unique=True)
    active     = Column(Boolean, default=True)
    sort       = Column(Integer, default=0)
    streaming_scope = Column(String(12), default="both")   # both | live | recorded
    created_at = Column(DateTime, default=func.now())


class VideoTask(Base):
    """Production manager -> teacher video task: thumbnail + deadline + review workflow."""
    __tablename__ = "video_tasks"

    id             = Column(Integer, primary_key=True)
    teacher_id     = Column(Integer, ForeignKey("teacher_profiles.id"))
    title          = Column(String(300))
    channel_id     = Column(Integer, ForeignKey("video_channels.id"), nullable=True)
    channel_name   = Column(String(160), default="")
    video_type     = Column(String(120), default="")      # Short Video / Long Video / One Shot / Strategy ...
    content_format = Column(String(12), default="")       # perf §41 explicit format override: long|short|reel|live
    thumbnail_b64  = Column(_B64TEXT, nullable=True)      # uploaded thumbnail image (compressed)
    thumbnail_link = Column(String(600), default="")      # ya drive link
    reference      = Column(Text, default="")             # manager ka reference/brief
    reference_video = Column(Text, default="")            # reference video link (clickable on teacher card)
    proposal_slide = Column(String(600), default="")      # teacher's proposed slide/PPT/PDF (R2 url)
    proposal_slide_name = Column(String(300), default="") # original file name of the slide
    proposal_refs = Column(Text, default="")              # JSON array of reference thumbnail URLs (multiple)
    proposal_slides = Column(Text, default="")            # JSON array of {url, name} for multiple slides
    proposal_media_note = Column(String(1000), default="") # teacher's note about the references / slides
    description    = Column(Text, default="")              # creator's topic description (youtuber)
    remarks        = Column(Text, default="")             # assignment remarks
    deadline       = Column(DateTime, nullable=True)
    status         = Column(String(20), default="assigned")
    # assigned -> submitted -> approved|editing_soon|editing_done|uploaded
    # rejected -> wapas assigned (reshoot, new deadline)
    proposed_by    = Column(String(10), default="admin")  # admin | teacher
    is_old         = Column(Boolean, default=False)   # pre-portal / purana content — is month count nahi
    proposal_ok    = Column(String(10), default="")       # pending | approved | rejected
    submitted_link = Column(String(600), default="")
    vintage        = Column(String(10), default="")       # "" unverified | new | old (admin verifies)
    submitted_at   = Column(DateTime, nullable=True)
    submitted_by_role = Column(String(30), default="")    # teacher | youtuber | production_manager | admin (kisne link submit kiya)
    submitted_by_name = Column(String(160), default="")   # submit karne wale ka naam (card pe dikhta hai)
    on_time        = Column(Boolean, nullable=True)       # submit ke waqt set
    reviewed       = Column(Boolean, default=False)       # admin check = checking blink off
    review_remarks = Column(Text, default="")             # rejection reason etc.
    reject_count   = Column(Integer, default=0)
    no_resubmit         = Column(Boolean, default=False)   # rejected with no re-submission allowed
    warned_24h     = Column(Boolean, default=False)
    warned_overdue = Column(Boolean, default=False)
    kind           = Column(String(20), default="normal") # normal | one_shot | rapid_revision | project
    subject        = Column(String(160), default="")      # special/project task ka subject (class ke saath — "Physics 12")
    collab_teacher_ids = Column(Text, default="")         # JSON list of ADDITIONAL teacher ids (collab task)
    collab_verified    = Column(Text, default="")         # JSON {teacher_id: true} — production manager per-teacher verify
    collab_not_completed = Column(Text, default="")        # JSON {teacher_id: true} — per-teacher "task not completed" (collab)
    submitted_by       = Column(Integer, nullable=True)   # collab: jis teacher ne actually submit kiya uski profile id
    status_history = Column(Text, default="")             # JSON [{s, at, note}] — status timeline
    chapter_excludes = Column(Text, default="")           # JSON [normalized titles] — chapters the PM/admin removed; auto-sync must NOT re-add these
    last_link_at   = Column(DateTime, nullable=True)      # special task me aakhri chapter link kab aaya
    admin_seen_at  = Column(DateTime, nullable=True)      # admin ne special update kab dekha (NEW blink)
    weekly_quota   = Column(Integer, default=0)           # project/one-shot: har week kitni videos chahiye
    weekly_day     = Column(String(12), default="")       # weekly deadline ka din — monday..sunday
    item_source    = Column(String(12), default="")       # project items kahan se: custom | syllabus
    streaming      = Column(String(20), default="")       # '' | recorded | live
    youtube_url    = Column(String(600), default="")      # published YouTube link (manager posts)
    yt_video_id    = Column(String(40), default="")       # extracted video id
    yt_views       = Column(Integer, nullable=True)       # last fetched view count
    yt_views_at    = Column(DateTime, nullable=True)      # last fetch time
    # ---- Production ecosystem (v-prod) — additive; legacy `status` stays untouched ----
    ref_code        = Column(String(30), default="")      # readable id e.g. VID-2026-000123
    creator_type    = Column(String(20), default="teacher")  # teacher | youtuber
    youtuber_id     = Column(Integer, ForeignKey("youtuber_profiles.id"), nullable=True)
    series_name     = Column(String(200), default="")     # youtuber "series/batch" grouping (chapters ke bina)
    approval_required = Column(Boolean, nullable=True)     # per-video override; NULL = use creator default
    lifecycle       = Column(String(30), default="")       # new state engine (see legacy `status` map)
    priority        = Column(String(10), default="normal") # normal | urgent
    editor_id       = Column(Integer, ForeignKey("production_staff_profiles.id"), nullable=True)
    graphics_id     = Column(Integer, ForeignKey("production_staff_profiles.id"), nullable=True)
    # per-role editor fields (PM sets in Assign Work "Editor" section)
    editor_deadline     = Column(DateTime, nullable=True)     # editor must finish editing by
    editor_instructions = Column(Text, default="")           # PM ka editor ke liye brief
    editor_reference    = Column(Text, default="")           # editor ke liye reference link/notes
    collab_editor_ids   = Column(Text, default="")           # JSON list of ADDITIONAL editor ids (collab edit)
    # ---- Urgent PAUSE REQUEST: PM/admin ne urgent task dete waqt is active task ko pause karne
    # ko bola + naya editor deadline set kiya. Editor ko urgent popup dikhta hai. Pause hote hi clear.
    pause_req          = Column(Boolean, default=False)      # PM ne is task ko pause karne ko bola
    pause_req_deadline = Column(DateTime, nullable=True)     # naya editor_deadline jo pause par lagega
    pause_req_by       = Column(String(120), default="")     # kisne bola (PM/Admin ka naam)
    pause_req_urgent_id = Column(Integer, nullable=True)     # jis urgent task ki wajah se (view details)
    pause_req_at       = Column(DateTime, nullable=True)     # kab bola
    upload_date         = Column(DateTime, nullable=True)     # tentative YouTube upload date (PM sets after edit approved)
    upload_remarks      = Column(Text, default="")           # upload note (jab fixed date na pata ho)
    thumbnail_required  = Column(Boolean, default=False)   # PM wants a thumbnail for this task
    editing_progress = Column(Integer, default=0)          # 0..100
    editing_started_at = Column(DateTime, nullable=True)
    editing_done_at    = Column(DateTime, nullable=True)
    editing_seconds    = Column(Integer, default=0)        # accumulated ACTIVE editing time (from sessions)
    edited_link     = Column(String(600), default="")      # editor-submitted final drive link
    edited_direct   = Column(Boolean, default=False)       # PM ne already-edited video seedha credit ki (no start/submit loop)
    editor_credited_by = Column(String(160), default="")   # kis PM/admin ne direct edit credit ki
    qc_status       = Column(String(20), default="")       # "" | pending | approved | changes
    revision_count  = Column(Integer, default=0)
    # TEACHER REVIEW of the edited video (creator / collab teacher checks before PM approves).
    teacher_review_status = Column(String(20), default="")  # "" | approved | changes
    teacher_review_note   = Column(Text, default="")        # mandatory note the teacher writes on approve
    teacher_reviewed_at   = Column(DateTime, nullable=True)
    teacher_reviewed_by   = Column(Integer, nullable=True)  # users.id of the teacher who approved
    teacher_reviewer_name = Column(String(120), default="")
    teacher_review_rating = Column(Integer, nullable=True)   # 1-5 stars the teacher gave the edit
    # deadline extension request (editor -> PM approval)
    deadline_req        = Column(DateTime, nullable=True)     # requested new deadline
    deadline_req_reason = Column(String(400), default="")     # editor's reason
    deadline_req_status = Column(String(20), default="")      # "" | pending | approved | rejected
    # PM quality rating (1..5) after approval
    quality_rating      = Column(Integer, nullable=True)      # editor/graphics work rating
    quality_note        = Column(String(400), default="")
    quality_dims        = Column(Text, default="")            # JSON: per-dimension sub-ratings
    ontime_appreciated  = Column(Boolean, default=False)      # on-time appreciation sent once
    remarks_audience    = Column(String(10), default="both")  # pm | editor | both (§31)
    on_hold         = Column(Boolean, default=False)
    project_editor_id = Column(Integer, nullable=True)    # whole-project assigned to this editor (production_staff_profiles.id) — Phase 3
    cancelled       = Column(Boolean, default=False)
    published_at    = Column(DateTime, nullable=True)
    students_notified = Column(Boolean, default=False)   # auto-sent YouTube link to teacher's students (once)
    created_at     = Column(DateTime, default=func.now())
    updated_at     = Column(DateTime, default=func.now(), onupdate=func.now())


class VideoTaskChapter(Base):
    """Special video task (One Shot / Rapid Revision) ke chapter/subject rows —
    har row pe teacher apna video link lagata hai, progress auto ginti hai."""
    __tablename__ = "video_task_chapters"

    id           = Column(Integer, primary_key=True)
    task_id      = Column(Integer, ForeignKey("video_tasks.id"), index=True)
    title        = Column(String(300))                    # chapter naam (rapid revision me subject naam)
    sort         = Column(Integer, default=0)
    link         = Column(String(600), default="")
    submitted_at = Column(DateTime, nullable=True)
    edit_status  = Column(String(20), default="")         # production: editing_soon / editing_done / uploaded
    changed_at   = Column(DateTime, nullable=True)        # v91: link add/update/remove kab hua (admin blink)
    vintage      = Column(String(10), default="")         # "" unverified | new | old (admin verifies)
    review_status = Column(String(20), default="")        # project video approval: ''=none/legacy | pending | approved | changes
    review_note   = Column(String(600), default="")       # PM/admin note when changes are requested
    reviewed_at   = Column(DateTime, nullable=True)        # when the video was approved / sent back
    editor_id     = Column(Integer, nullable=True)         # single project-video assigned to this editor (production_staff_profiles.id)
    graphics_id   = Column(Integer, nullable=True)         # single project-video thumbnail assigned to this graphics designer
    assigned_at   = Column(DateTime, nullable=True)        # when this video was assigned to an editor
    edit_state    = Column(String(20), default="")        # '' | assigned | editing | edited (editor workflow — Phase 4 drives editing/edited)
    edited_link   = Column(String(600), default="")       # editor-submitted edited video (Phase 4)
    editing_started_at = Column(DateTime, nullable=True)   # when the editor started editing this video
    edited_at     = Column(DateTime, nullable=True)        # when the editor submitted the edited video
    editing_progress = Column(Integer, default=0)          # % editing done (task-like progress for project videos)
    progress_note = Column(String(400), default="")        # last progress/pause remark from the editor
    gfx_state     = Column(String(20), default="")        # '' | assigned | done (graphics thumbnail workflow)
    thumb_approved_at = Column(DateTime, nullable=True)    # perf §9: when PM finalized the chapter thumbnail
    thumb_revision    = Column(Integer, default=0)         # perf §9: thumbnail revision rounds
    thumb_quality     = Column(Integer, nullable=True)     # perf §9: PM thumbnail quality 1-5
    students_notified = Column(Boolean, default=False)     # auto-sent chapter YouTube link to teacher's students (once)
    thumbnail_link = Column(String(600), default="")       # graphics-submitted thumbnail for this video
    thumb_refs    = Column(Text, default="")               # JSON list of reference thumbnail URLs (PM -> graphics)
    deadline      = Column(DateTime, nullable=True)         # per-video deadline set at assign time (editor/graphics submit by this)
    # ---- Edited-video QC review (editor submits edited link -> PM/Admin + Teacher check it) ----
    qc_status          = Column(String(20), default="")     # PM/Admin QC on the EDITED video: '' | pending | approved | changes
    qc_note            = Column(String(600), default="")    # PM/Admin note when QC changes are requested
    edit_review_status = Column(String(20), default="")     # Teacher's review of the EDITED video: '' | pending | approved | changes
    edit_review_note   = Column(String(600), default="")    # Teacher's note on the edited video
    edit_reviewer_name = Column(String(160), default="")    # which teacher reviewed the edited video
    edit_review_rating = Column(Integer, nullable=True)     # teacher's 1-5 star rating of the edit
    qc_revision        = Column(Integer, default=0)         # how many QC change rounds this edit went through
    # ---- Canonical chapter lifecycle (single source of truth) + inheritance + publishing ----
    lifecycle        = Column(String(30), default="")       # canonical state; '' = derive from legacy fields
    editor_inherited = Column(Boolean, default=False)       # True = editor came from whole-project assignment (not an explicit per-chapter pick)
    event_log        = Column(Text, default="")             # JSON list of {at, kind, note} — restart-safe chapter timeline
    # chapter-level YouTube publishing (one chapter = one upload; never the parent project's url)
    youtube_url      = Column(String(600), default="")
    yt_video_id      = Column(String(40), default="")
    upload_date      = Column(DateTime, nullable=True)      # scheduled upload date (PM sets)
    upload_remarks   = Column(Text, default="")
    uploaded_at      = Column(DateTime, nullable=True)      # when the YouTuber posted the URL
    published_at     = Column(DateTime, nullable=True)
    youtuber_id      = Column(Integer, nullable=True)       # production_staff_profiles.id of the publisher
    # ======================================================================
    # FIRST-CLASS PARITY FIELDS (additive) — a chapter is a full production task.
    # ======================================================================
    # ---- source-video submission audit (who submitted the link; PM can submit on behalf) ----
    submitted_by_role = Column(String(30), default="")      # teacher | production_manager | admin | youtuber
    submitted_by_name = Column(String(160), default="")     # display name of whoever submitted the link
    on_time           = Column(Boolean, nullable=True)       # was the source submitted on/before the deadline
    reject_count      = Column(Integer, default=0)           # how many times the source video was rejected/reshot
    revision_count    = Column(Integer, default=0)           # overall edit revision rounds (parity with VideoTask)
    no_resubmit       = Column(Boolean, default=False)       # source rejected with no re-submission allowed
    # ---- rich editor assignment (parity with VideoTask assign-editor) ----
    editor_deadline     = Column(DateTime, nullable=True)    # editor must finish by (per-chapter)
    editor_instructions = Column(Text, default="")           # PM brief for the editor
    editor_reference    = Column(Text, default="")           # editor reference link / notes
    collab_editor_ids   = Column(Text, default="")           # JSON list of ADDITIONAL editor ids (collab edit — parity with VideoTask)
    priority            = Column(String(10), default="normal")  # normal | urgent
    # ---- editor DEADLINE-EXTENSION request (parity with VideoTask.deadline_req) ----
    deadline_req        = Column(DateTime, nullable=True)    # editor-requested new editor_deadline (pending PM approval)
    deadline_req_reason = Column(String(400), default="")    # editor's reason for the extension
    deadline_req_status = Column(String(20), default="")     # '' | pending | approved | rejected
    # ---- PM editor QUALITY rating (SEPARATE from teacher's edit_review_rating) ----
    quality_rating    = Column(Integer, nullable=True)       # PM 1-5 rating of the editor's work
    quality_note      = Column(String(400), default="")      # PM quality note
    quality_dims      = Column(Text, default="")             # JSON per-dimension sub-ratings (parity)
    editor_credited_by= Column(String(160), default="")      # set when PM credits an existing/off-portal edit
    edited_direct     = Column(Boolean, default=False)       # edit was credited directly (no start/submit loop)
    # ---- richer GRAPHICS workflow (multi reference, multi candidate, review, direct/credit) ----
    thumb_instructions = Column(Text, default="")            # PM thumbnail brief for the designer
    thumb_candidates   = Column(Text, default="")            # JSON list of the CURRENT submitted candidate thumbnail urls
    thumb_candidate_history = Column(Text, default="")       # JSON list of {round, at, urls[]} — every submitted round
    thumb_quality_note = Column(String(400), default="")     # PM note on the chosen thumbnail
    thumb_started_at   = Column(DateTime, nullable=True)     # designer started
    thumb_submitted_at = Column(DateTime, nullable=True)     # designer submitted candidates
    thumb_credited_by  = Column(String(160), default="")     # set when PM credits an existing/off-portal thumbnail
    thumb_direct       = Column(Boolean, default=False)      # thumbnail uploaded/credited directly by PM (no review loop)
    thumb_change_note  = Column(String(600), default="")     # latest PM "changes requested" note on the thumbnail (designer sees it immediately)
    thumb_quality_dims = Column(Text, default="")            # JSON per-dimension sub-ratings for the chapter thumbnail
    # ---- SEPARATE department deadlines + assignment timestamps (editor vs graphics are independent) ----
    graphics_deadline  = Column(DateTime, nullable=True)     # graphics must finish the thumbnail by (SEPARATE from editor_deadline)
    editor_assigned_at   = Column(DateTime, nullable=True)   # when the editor was assigned (turnaround/perf; distinct from legacy assigned_at)
    graphics_assigned_at = Column(DateTime, nullable=True)   # when the graphics designer was assigned
    # ---- administrative reconciliation (existing external work linked in, not pipeline-produced) ----
    reconciled         = Column(Boolean, default=False)      # YouTube URL linked via explicit admin reconciliation
    reconciled_by      = Column(String(160), default="")     # who reconciled / linked the existing video


class VideoViewSnapshot(Base):
    """Real-time YouTube views ka history — har refresh pe ek row, taaki
    date/time-wise graph aur growth dikhaya ja sake."""
    __tablename__ = "video_view_snapshots"

    id          = Column(Integer, primary_key=True)
    task_id     = Column(Integer, ForeignKey("video_tasks.id"), index=True)
    views       = Column(Integer, default=0)
    captured_at = Column(DateTime, default=func.now(), index=True)


class DppEvent(Base):
    """DPP view/download tracking — kaunse student ne kab view/download kiya."""
    __tablename__ = "dpp_events"

    id         = Column(Integer, primary_key=True)
    pack_id    = Column(Integer, ForeignKey("dpp_packs.id"))
    student_id = Column(Integer, ForeignKey("student_profiles.id"))
    event      = Column(String(10), default="view")   # view | download
    created_at = Column(DateTime, default=func.now())


class DppChunk(Base):
    """Chunked upload ke parts — slow/strict networks pe bada single request mar
    jata hai, isliye file chhote chunks me aati hai aur assemble hoti hai."""
    __tablename__ = "dpp_chunks"

    id         = Column(Integer, primary_key=True)
    pack_id    = Column(Integer, ForeignKey("dpp_packs.id"))
    student_id = Column(Integer, ForeignKey("student_profiles.id"))
    upload_key = Column(String(64), index=True)
    idx        = Column(Integer)
    total      = Column(Integer)
    filename   = Column(String(250), default="")
    data       = Column(_FILETEXT)                 # base64 chunk (no dataURL prefix)
    created_at = Column(DateTime, default=func.now())


class Notification(Base):
    __tablename__ = "notifications"

    id         = Column(Integer, primary_key=True)
    user_id    = Column(Integer, ForeignKey("users.id"))
    title      = Column(String(200))
    message    = Column(Text)
    notif_type = Column(String(50))   # reschedule_approved, reschedule_rejected, new_notes, test_reminder, doubt_resolved
    link       = Column(String(500), nullable=True)  # video_task link — click pe open
    image_url  = Column(String(500), nullable=True)  # v86: teacher photo endpoint — notification avatar
    is_read    = Column(Boolean, default=False)
    created_at = Column(DateTime, default=func.now())
    # v93: sent-notification views tracking (teacher → students batches)
    sender_id   = Column(Integer, nullable=True)      # bhejne wale user ka id
    sender_role = Column(String(20), nullable=True)   # teacher | admin
    batch_key   = Column(String(40), nullable=True)   # ek send = ek batch
    batch_label = Column(String(160), nullable=True)  # e.g. "Physics" / "All My Students"
    read_at     = Column(DateTime, nullable=True)     # kab dekha
    clicked_at  = Column(DateTime, nullable=True)     # kab link pe click kiya (video link tracking)

    user = relationship("User", back_populates="notifications")

    @validates("title", "message")
    def _clean_notif_text(self, key, value):
        # Har notification title/body yaha se emoji-free ho jaata hai (write-time).
        return _notif_clean(value)


# ===== UNIVERSAL AUTO-PUSH: har Notification pe phone push (app BAND ho tab bhi), SAB portals =====
# Poore app me (teacher / student / admin / PM / editor / graphics / youtuber — SAB portals aur SAB
# sections) jahan bhi Notification row banti hai, yahan se apne-aap web-push chala jaata hai -> app
# band ho tab bhi phone par notification. Jin central helpers (notify / _emit_class_notif /
# _vt_notify) ne PEHLE hi khud push kar diya, wo apne Notification object par `_mvs_pushed=True`
# set karte hain -> yahan skip (double push nahi). Recipient ka SAHI app push_service worker ROLE
# se khud route karta hai; deep-link notif_type/link se banti hai.
#
# Push COMMIT ke BAAD jaata hai (after_flush me fields capture, after_commit me bhejo, after_rollback
# me clear) -> agar transaction rollback ho to jo notification save hi nahi hui uska push kabhi nahi
# jaata (ye _vt_push wale "rollback pe spam" bug se bachne ka hi tareeqa hai, ab universal).
from sqlalchemy import event as _sa_event
from sqlalchemy.orm import Session as _SASession


def _mvs_push_url(ntype, link):
    link = link or ""
    if isinstance(link, str) and (link.startswith("http://") or link.startswith("https://")):
        return link                          # external (video) link -> seedha
    ntype = (ntype or "").strip()
    if ntype:
        ref = ""
        if isinstance(link, str) and link.startswith("mvsnav:"):
            ref = link.split("mvsnav:", 1)[1] or ""
        # portal-agnostic deep-link; worker recipient ke role se sahi portal prefix laga deta hai
        return "/?nt=" + ntype + (("&nr=" + ref) if ref else "")
    return "/"


@_sa_event.listens_for(_SASession, "after_flush")
def _mvs_collect_notif_push(session, flush_context):
    try:
        pend = None
        for obj in session.new:
            if isinstance(obj, Notification) and not getattr(obj, "_mvs_pushed", False):
                if pend is None:
                    pend = session.info.setdefault("_mvs_push", [])
                pend.append((obj.user_id, obj.title, obj.message, obj.notif_type, obj.link))
    except Exception:
        pass


@_sa_event.listens_for(_SASession, "after_commit")
def _mvs_emit_notif_push(session):
    rows = session.info.pop("_mvs_push", None)
    if not rows:
        return
    try:
        import push_service
        if not push_service.enabled():
            return
        for (uid, title, body, ntype, link) in rows:
            try:
                if not uid:
                    continue
                push_service.enqueue([uid], (title or "MVS Foundation"), (body or ""),
                                     url=_mvs_push_url(ntype, link))
            except Exception:
                pass
    except Exception:
        pass


@_sa_event.listens_for(_SASession, "after_rollback")
def _mvs_clear_notif_push(session):
    try:
        session.info.pop("_mvs_push", None)
    except Exception:
        pass


# =============================================
# AVAILABLE SUBJECTS (admin-managed master list per class)
# =============================================
class AvailableSubject(Base):
    __tablename__ = "available_subjects"

    id          = Column(Integer, primary_key=True)
    class_level = Column(String(5))    # "10" or "12"
    name        = Column(String(120))
    code        = Column(String(20))
    mode        = Column(String(12), default="live")   # live | recorded
    is_active   = Column(Boolean, default=True)

# =============================================
# TIMETABLE ENTRY (chapter + part + date + day; from Excel upload)
# =============================================
class TimetableEntry(Base):
    __tablename__ = "timetable_entries"

    id          = Column(Integer, primary_key=True)
    teacher_id  = Column(Integer, ForeignKey("teacher_profiles.id"))
    subject     = Column(String(60))
    class_name  = Column(String(40))
    batch_id    = Column(Integer, ForeignKey("batches.id"), nullable=True)  # batch-scoped timetable (Phase 3; NULL = legacy/global)
    archive_gen_id = Column(Integer, nullable=True, index=True)  # Batch Restart: NULL = active/current; set = archived generation (batch_archives.id)
    chapter     = Column(Text)
    part        = Column(String(200), nullable=True)
    entry_date  = Column(Date, nullable=True)
    day         = Column(String(20), nullable=True)
    time_text   = Column(String(40), nullable=True)
    entry_type  = Column(String(20), default="chapter")  # chapter | event
    status      = Column(String(20), default="approved") # approved | pending  (teacher extra-class needs approval)
    shift_plan   = Column(Text, nullable=True)   # extra-class ke saath auto-shift ka plan (JSON)
    completed       = Column(Boolean, default=False)
    completed_at    = Column(DateTime, nullable=True)
    topic_covered   = Column(Text, nullable=True)
    start_time      = Column(String(20), nullable=True)
    end_time        = Column(String(20), nullable=True)
    homework        = Column(Text, nullable=True)
    dpp_given       = Column(Boolean, default=False)
    remarks         = Column(Text, nullable=True)
    # Same-time grouped report: jab teacher ek physical class (same subject+date+time) ki report
    # submit karta hai jo kai batches me hai -> sister entries ko mirror maan lete hain. Mirror
    # entry har tarah se complete dikhti hai (student notes + batch view), par teacher ke WORK
    # metrics (hours + class count) me count NAHI hoti -> ek class ek hi baar gini jaati hai.
    mirror_of_id    = Column(Integer, nullable=True, index=True)  # NULL = primary/standalone; set = is primary ka mirror
    resched_by      = Column(String(20), nullable=True)  # v86: kaun move kiya — teacher | admin | leave (NULL = kabhi move nahi)
    youtube_link    = Column(String(300), nullable=True)  # class on YouTube -> student gets a blinking "Watch" button
    # EXPLICIT test<->timetable link: jab teacher test create/edit karte waqt is slot ko apni
    # timetable se jodta hai -> yahan us test (Exam) ka id set hota hai. Set => slot DONE (test ke
    # through), aur student ko is din "Open Test" dikhta hai (guessing nahi, deterministic).
    linked_test_id  = Column(Integer, nullable=True, index=True)
    # Class-start push notifications (scheduler dedup): ek class ki "30-min soon" aur "LIVE" push
    # sab students ko sirf EK baar jaaye -> jab bhej di jaaye to yahan timestamp set ho jaata hai.
    notif_soon_at   = Column(DateTime, nullable=True)
    notif_live_at   = Column(DateTime, nullable=True)
    created_at  = Column(DateTime, default=func.now())


class StudioReport(Base):
    """v97: admin / studio manager ka class report — timetable ki kisi bhi class
    (part ya event) pe status + notes. Ek entry pe ek report (upsert); baad me
    edit ki ja sakti hai. Teacher ke lecture report se ALAG hai — ye studio /
    centre side ka internal note hai (recording, setup, issues...)."""
    __tablename__ = "studio_reports"

    id          = Column(Integer, primary_key=True)
    entry_id    = Column(Integer, ForeignKey("timetable_entries.id"), unique=True, index=True)
    # snapshot fields — entry baad me move/edit ho to bhi report ka context bana rahe
    entry_date  = Column(String(12), default="")        # YYYY-MM-DD
    day         = Column(String(20), default="")
    time_str    = Column(String(40), default="")
    subject     = Column(String(120), default="")
    class_name  = Column(String(60), default="")
    chapter     = Column(String(300), default="")
    part        = Column(String(300), default="")
    status      = Column(String(20), default="held")    # held | issues | cancelled
    notes       = Column(Text, default="")
    reporter    = Column(String(160), default="")       # studio manager / admin ka naam
    # v98: teacher report jaisa — actual class timing + class notes (PDF) upload
    start_time  = Column(String(20), default="")
    end_time    = Column(String(20), default="")
    notes_file_b64  = Column(_FILETEXT, nullable=True)  # base64 (dataURL ok) — class notes PDF
    notes_file_name = Column(String(255), default="")
    notes_file_mime = Column(String(100), default="")
    created_by  = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at  = Column(DateTime, default=func.now())
    updated_at  = Column(DateTime, default=func.now(), onupdate=func.now())

# =============================================
# STUDY MATERIAL (PDF stored as base64 in DB) — notes / dpp / test / answer
# =============================================
from sqlalchemy import Text as _Text
try:
    from sqlalchemy.dialects.mysql import LONGTEXT as _LONGTEXT
    _BIGTEXT = _Text().with_variant(_LONGTEXT, "mysql")
except Exception:
    _BIGTEXT = _Text()

class Material(Base):
    __tablename__ = "materials"

    id            = Column(Integer, primary_key=True)
    teacher_id    = Column(Integer, ForeignKey("teacher_profiles.id"), nullable=True)
    teacher_name  = Column(String(120), nullable=True)
    subject       = Column(String(60))
    class_name    = Column(String(40), nullable=True)
    chapter       = Column(_Text, nullable=True)   # crash-course multi-chapter (" | " join) VARCHAR(200) me fit nahi hota -> TEXT
    part          = Column(_Text, nullable=True)   # which class/part of the chapter (multi-part bhi ho sakta hai) -> TEXT
    material_type = Column(String(20))    # notes | dpp | test | answer | other
    category      = Column(String(60), nullable=True)   # for 'other' materials
    title         = Column(String(200), nullable=True)
    filename      = Column(String(200), nullable=True)
    content_b64   = Column(_BIGTEXT)       # base64 PDF
    duration_min  = Column(Integer, nullable=True)   # for tests
    parent_id     = Column(Integer, nullable=True)   # answer -> test id
    marks         = Column(String(20), nullable=True)  # teacher's marks on a submission
    student_id    = Column(Integer, nullable=True)    # answer -> who submitted
    student_name  = Column(String(120), nullable=True)
    medium        = Column(String(20), nullable=True)    # Hindi | English (for question bank)
    is_global     = Column(Boolean, default=False)        # visible to ALL students
    batch_id      = Column(Integer, ForeignKey("batches.id"), nullable=True)  # batch-scoped classes material (NULL = global/legacy, shown to all)
    archive_gen_id = Column(Integer, nullable=True, index=True)  # Batch Restart: NULL = active; set = archived generation
    external_link = Column(String(500), nullable=True)    # original PDF link (no-compress option)
    approval_status = Column(String(20), default="approved")  # approved | pending | rejected
    created_at    = Column(DateTime, default=func.now())

class MaterialView(Base):
    __tablename__ = "material_views"
    id          = Column(Integer, primary_key=True)
    material_id = Column(Integer, index=True)
    student_id  = Column(Integer, index=True)
    action      = Column(String(12))   # view | download
    created_at  = Column(DateTime, default=func.now())

class ExamView(Base):
    """Student engagement with a test: opened it, or downloaded the paper."""
    __tablename__ = "exam_views"
    id          = Column(Integer, primary_key=True)
    exam_id     = Column(Integer, index=True)
    student_id  = Column(Integer, index=True)
    action      = Column(String(12))   # view | download
    created_at  = Column(DateTime, default=func.now())


class Exam(Base):
    __tablename__ = "exams"
    id          = Column(Integer, primary_key=True)
    teacher_id  = Column(Integer, index=True)
    teacher_name= Column(String(120))
    subject     = Column(String(120))
    title       = Column(String(200))
    chapter     = Column(String(200), nullable=True)
    class_name  = Column(String(50), default="")            # "Class 10" / "Class 12" — "" = sabhi classes
    test_type   = Column(String(20), default="subjective")  # mcq | subjective
    medium      = Column(String(20), default="English")     # English | Hindi | Bilingual
    total_marks = Column(Integer, default=0)
    duration_min= Column(Integer, default=60)
    scheduled_at= Column(DateTime, nullable=True)        # test goes live at this date/time
    is_active   = Column(Boolean, default=True)
    batch_id    = Column(Integer, ForeignKey("batches.id"), nullable=True)  # batch-scoped test (NULL = global/legacy). ORM me na hone se _exam_batch_filter scoping OFF ho jaata tha.
    archive_gen_id = Column(Integer, nullable=True, index=True)  # Batch Restart: NULL = active; set = archived generation
    q_pdf       = Column(_BIGTEXT, nullable=True)   # Mission 75 PDF mode — question paper (R2 ref/base64)
    s_pdf       = Column(_BIGTEXT, nullable=True)   # answer/solution paper (students ko time khatam hone par)
    q_count     = Column(Integer, default=0)        # PDF test — total questions (attempted-count ke liye)
    copy_group  = Column(String(40), nullable=True) # fresh copy ko alag card dene ke liye (NULL = purani sig-based grouping)
    created_at  = Column(DateTime, default=func.now())
    # ---- Public shareable test (Google-Form style link; guests bina login de sakein) ----
    public_token   = Column(String(40), nullable=True, index=True)  # random slug — /t/<token>
    public_enabled = Column(Boolean, default=False)                 # link ON/OFF
    public_fields  = Column(String(200), default="")                # guest se maangne wale optional fields (CSV: email,class,city,nios_ref). name+phone hamesha required.
    public_field_config = Column(Text, default="")                   # rich JSON config: dropdown (class) + custom fields (Google-Form style)
    public_views   = Column(Integer, default=0)                      # kitne logo ne public link khola (tracker)
    # ---- Competitive scoring (Phase 1): NORMAL = har question apne max_marks; COMPETITIVE = +4/-1/0 JEE-style ----
    exam_mode       = Column(String(16), default="NORMAL")           # NORMAL | COMPETITIVE
    mark_correct    = Column(Float, default=1.0)                     # COMPETITIVE: har sahi answer ke marks (+4)
    mark_wrong      = Column(Float, default=0.0)                     # COMPETITIVE: har galat answer ke marks (-1, negative allowed)
    mark_unanswered = Column(Float, default=0.0)                     # COMPETITIVE: blank chhode question ke marks (0)
    # ---- Integrity / Secure mode (Phase 3): OFF (default) = kuch nahi; STANDARD = tab-switch detect+warn+flag;
    #      STRICT = fullscreen + copy/paste block + max_violations ke baad auto-submit ----
    integrity_mode  = Column(String(16), default="OFF")             # OFF | STANDARD | STRICT
    max_violations  = Column(Integer, default=3)                    # itne violations ke baad STRICT me auto-submit
    # ---- Randomization (Phase 4): har student ko questions/options alag order me (nakal mushkil) ----
    randomize_questions = Column(Boolean, default=False)            # questions ka order har student ke liye shuffle
    randomize_options   = Column(Boolean, default=False)            # har question ke options ka order shuffle
    # ---- Ranking visibility (Phase 5): per-test control. Marks hamesha dikhte hain; ranking:
    #      "auto"   = pehle jaisa (non-scheduled live, scheduled time-khatam ke baad auto)
    #      "manual" = teacher/admin ke "Declare ranking" dabane par hi dikhega (ranking_declared)
    #      "off"    = ranking kabhi nahi, sirf marks
    ranking_mode     = Column(String(16), default="auto")          # auto | manual | off
    ranking_declared = Column(Boolean, default=False)              # manual mode: declare hone par True
    # ---- Scholarship result mode: normal ranking ke bajaye "selected students + allotted batch"
    #      flow. Student phone se result check karta hai; select hua to batch + congrats, warna
    #      professional message + discount offers. ----
    result_type         = Column(String(20), default="ranking")    # ranking | scholarship
    scholarship_declared = Column(Boolean, default=False)          # admin ne result declare kiya?
    discount_batches    = Column(_B64TEXT, nullable=True)          # JSON: non-selected ke liye discount course cards [{title,img(base64),price,old,url,desc}]
    discount_banner     = Column(_B64TEXT, nullable=True)          # uploaded promo banner (base64 data URL) — top of discount section


class ScholarshipResult(Base):
    """Scholarship test ki SELECTED students list (answer key). Admin bharta hai (name+batch
    auto, phone manual) ya Excel bulk-upload. Student ke phone se match hota hai."""
    __tablename__ = "scholarship_results"
    id          = Column(Integer, primary_key=True)
    exam_id     = Column(Integer, index=True)
    rank_no     = Column(Integer, default=0)            # list order (top 10 upar)
    name        = Column(String(160), default="")
    batch       = Column(String(220), default="")      # allotted batch (public dikhega)
    phone       = Column(String(20), default="", index=True)  # ONLY backend/match — public kabhi nahi
    created_at  = Column(DateTime, default=func.now())


class ScholarshipCheck(Base):
    """Har student jo result check karta hai uska log (admin ke liye). name+class sirf backend
    data; match SIRF phone se hota hai."""
    __tablename__ = "scholarship_checks"
    id            = Column(Integer, primary_key=True)
    exam_id       = Column(Integer, index=True)
    name          = Column(String(160), default="")
    phone         = Column(String(20), default="", index=True)
    student_class = Column(String(60), default="")
    matched       = Column(Boolean, default=False)     # selected mila?
    matched_batch = Column(String(220), default="")    # select hua to kaunsa batch
    checked_at    = Column(DateTime, default=func.now())
    ip            = Column(String(60), default="")


class ScholarshipBatchClick(Base):
    """Non-selected student jab discount batch card par click karta hai uska log — admin ke
    live tracker ke liye (kis batch par kitne clicks, kitne distinct students, top batch)."""
    __tablename__ = "scholarship_batch_clicks"
    id          = Column(Integer, primary_key=True)
    exam_id     = Column(Integer, index=True)
    batch_title = Column(String(220), default="")
    batch_url   = Column(String(800), default="")
    phone       = Column(String(20), default="", index=True)  # ONLY backend; distinct-student count ke liye
    clicked_at  = Column(DateTime, default=func.now())
    ip          = Column(String(60), default="")


class PublicMarketing(Base):
    """Universal marketing config — SABHI public tests par chalti hai (singleton row id=1).
    Non-joined students ko submit ke baad banner + batch offers (class-wise) dikhte hain.
    join_batches = 'Are you joined our batch?' Yes dropdown me dikhne wale batch names."""
    __tablename__ = "public_marketing"
    id           = Column(Integer, primary_key=True)   # hamesha 1
    enabled      = Column(Boolean, default=True)
    banner       = Column(_B64TEXT, nullable=True)      # base64 promo banner
    batches      = Column(_B64TEXT, nullable=True)      # JSON: [{title,img(base64),price,old,url,desc,tag,cls}]
    join_batches = Column(Text, nullable=True)          # JSON: ["Lakshya Science", ...] (Yes dropdown)


class PublicTestClick(Base):
    """Universal public-test marketing: batch card click log (admin tracker ke liye).
    Non-joined ("No") student jab kisi offer batch par click karta hai — uski details yahan."""
    __tablename__ = "public_test_clicks"
    id            = Column(Integer, primary_key=True)
    exam_id       = Column(Integer, index=True)
    test_title    = Column(String(220), default="")
    batch_title   = Column(String(220), default="")
    name          = Column(String(160), default="")
    phone         = Column(String(20), default="", index=True)
    student_class = Column(String(60), default="")
    clicked_at    = Column(DateTime, default=func.now())
    ip            = Column(String(60), default="")


class MVSService(Base):
    """MVS Services — admin-managed products (TMA service, Handwritten Practical Files, etc.)
    jo students ke portal (Materials > MVS Services) me premium cards ke roop me dikhte hain.
    Targeting: class-wise, session-wise, batch-wise (multiple) + practical-subject condition."""
    __tablename__ = "mvs_services"
    id            = Column(Integer, primary_key=True)
    kind          = Column(String(20), default="link")   # "link" (redirect product) | "practical" (handwritten practical files — needs practical subjects)
    title         = Column(String(220), default="")
    description   = Column(String(600), default="")
    thumbnail     = Column(_B64TEXT, nullable=True)       # base64 card image
    link          = Column(String(800), default="")      # external buy/redirect URL
    price         = Column(String(40), default="")
    old_price     = Column(String(40), default="")
    tag           = Column(String(60), default="")        # e.g. "Limited Offer"
    active        = Column(Boolean, default=False)        # admin toggle -> students ko dikhe
    target_class   = Column(String(10), default="")       # "" (all) | "10" | "12"
    target_session = Column(String(60), default="")       # "" (all) | specific exam session
    target_batches = Column(Text, nullable=True)          # JSON list of batch names; empty = all batches
    require_practical = Column(Boolean, default=False)     # sirf un students ko jinke paas practical subjects hain
    sort          = Column(Integer, default=0)
    created_at    = Column(DateTime, default=func.now())


class MVSServiceInteraction(Base):
    """Ek student + ek service ki interaction — click + purchase response (yes/no) + amount +
    payment screenshot. Admin live tracker/sales/export isi se bante hain."""
    __tablename__ = "mvs_service_interactions"
    id            = Column(Integer, primary_key=True)
    service_id    = Column(Integer, index=True)
    student_id    = Column(Integer, index=True)
    student_name  = Column(String(160), default="")
    student_phone = Column(String(20), default="", index=True)
    student_class = Column(String(20), default="")
    clicked_at    = Column(DateTime, nullable=True)        # pehli Explore click
    response      = Column(String(8), default="")           # "" (pending) | "yes" | "no"
    amount        = Column(Float, nullable=True)
    screenshot    = Column(_B64TEXT, nullable=True)         # base64 payment screenshot (yes par)
    responded_at  = Column(DateTime, nullable=True)


class LiveEvent(Base):
    """Admin-set event / live class — student dashboard pe full-width premium countdown banner.
    start_at ek UTC ISO string hai (client-side countdown ke liye). video_url se YouTube thumbnail
    client-side auto-derive hota hai."""
    __tablename__ = "live_events"
    id           = Column(Integer, primary_key=True)
    title        = Column(String(220), default="")
    subtitle     = Column(String(400), default="")
    url          = Column(String(800), default="")      # join / redirect link
    video_url    = Column(String(800), default="")      # YouTube URL (thumbnail auto)
    start_at     = Column(String(40), default="")        # UTC ISO string e.g. 2026-11-13T11:30:00.000Z
    active       = Column(Boolean, default=False)
    target_class = Column(String(10), default="")        # "" | "10" | "12"
    target_batch_id = Column(Integer, nullable=True)     # optional: sirf is batch ke students ko dikhe
    sort         = Column(Integer, default=0)
    created_at   = Column(DateTime, default=func.now())


class LiveEventClick(Base):
    """Event banner ke 'Join Now' pe click — admin tracker (kitne students ne click kiya + list).
    Ek student + ek event ki ek hi row (repeat click par time update)."""
    __tablename__ = "live_event_clicks"
    id            = Column(Integer, primary_key=True)
    event_id      = Column(Integer, index=True)
    student_id    = Column(Integer, index=True)
    student_name  = Column(String(160), default="")
    student_phone = Column(String(20), default="")
    student_class = Column(String(20), default="")
    clicked_at    = Column(DateTime, default=func.now())


class PublicExamAttempt(Base):
    """Guest (non-portal) student ka attempt jo shareable public link se aaya. Portal ke asli
    StudentProfile se bilkul alag — ye sirf lead/exam data capture karta hai, export ke liye."""
    __tablename__ = "public_exam_attempts"
    id            = Column(Integer, primary_key=True)
    exam_id       = Column(Integer, ForeignKey("exams.id"), index=True)
    name          = Column(String(160))
    phone         = Column(String(20), index=True)
    email         = Column(String(160), nullable=True)
    class_course  = Column(String(120), nullable=True)
    city          = Column(String(120), nullable=True)
    nios_ref      = Column(String(60), nullable=True)
    extra         = Column(JSON, nullable=True)        # future custom fields
    mcq_answers   = Column(JSON, nullable=True)         # q_no -> selected option text
    total_awarded = Column(Float, default=0)
    total_marks   = Column(Integer, default=0)
    correct_count = Column(Integer, default=0)
    wrong_count   = Column(Integer, default=0)     # Competitive breakdown: galat answers
    unanswered_count = Column(Integer, default=0)  # Competitive breakdown: blank chhode
    q_total       = Column(Integer, default=0)
    violations    = Column(Integer, default=0)     # Integrity: kitne tab-switch/exit violations hue
    flagged       = Column(Boolean, default=False) # Integrity: review ke liye flag (violations > 0 ya auto-submit)
    integrity_log = Column(JSON, nullable=True)    # Integrity: events ki list (type, at) — admin review
    ip            = Column(String(50), nullable=True)
    created_at    = Column(DateTime, default=func.now(), index=True)


class PublicExamSession(Base):
    """Server-authoritative attempt session for a PUBLIC test (Phase 2).
    Timer ab server se chalta hai — student ke reload/band karne pe time reset nahi hota,
    aur time khatam hone par server ke hisaab se auto-submit hota hai.
    Ek (exam_id, phone) ka ek hi session — dusri baar Start karne pe wahi resume hota hai."""
    __tablename__ = "public_exam_sessions"
    id            = Column(Integer, primary_key=True)
    exam_id       = Column(Integer, ForeignKey("exams.id"), index=True)
    phone         = Column(String(20), index=True)
    name          = Column(String(160), nullable=True)
    details       = Column(JSON, nullable=True)      # register form (email/class/city...) — finalize ke liye
    started_at    = Column(DateTime)                 # server IST wall-clock jab student ne Start kiya
    expires_at    = Column(DateTime, nullable=True)  # started_at + duration (NULL = untimed test)
    duration_min  = Column(Integer, default=0)       # start ke waqt ka snapshot (duration baad me badle to bhi locked)
    answers       = Column(JSON, nullable=True)      # autosave: q_no -> selected option (refresh pe wapas aa jaate hain)
    submitted     = Column(Boolean, default=False)   # final ho gaya (resume band)
    auto_submitted= Column(Boolean, default=False)   # time khatam hone par server/ client ne khud submit kiya
    violations    = Column(Integer, default=0)       # Integrity: running violation count (tab-switch/exit/copy...)
    integrity_log = Column(JSON, nullable=True)      # Integrity: events ki list (type, at, seq)
    created_at    = Column(DateTime, default=func.now())
    updated_at    = Column(DateTime, default=func.now())


class ExamQuestion(Base):
    __tablename__ = "exam_questions"
    id          = Column(Integer, primary_key=True)
    exam_id     = Column(Integer, index=True)
    q_no        = Column(Integer)
    question_text = Column(Text)
    max_marks   = Column(Integer, default=1)
    model_answer= Column(Text, nullable=True)      # for subjective AI grading
    options     = Column(JSON, nullable=True)      # for mcq: ["A","B","C","D"]
    correct_option = Column(String(255), nullable=True)  # for mcq: correct option text
    image_b64   = Column(_BIGTEXT, nullable=True)  # optional figure attached to the question
    question_text_hi   = Column(Text, nullable=True)       # Hindi version (bilingual)
    model_answer_hi    = Column(Text, nullable=True)       # Hindi model answer (bilingual)
    options_hi         = Column(JSON, nullable=True)       # Hindi mcq options (bilingual)
    model_answer_image = Column(_BIGTEXT, nullable=True)   # optional diagram for the model answer
    alt_image_b64      = Column(_BIGTEXT, nullable=True)   # figure for the part after an "OR" alternative
    explanation        = Column(Text, nullable=True)       # mcq: shown to students after submit
    explanation_hi     = Column(Text, nullable=True)       # Hindi explanation (bilingual)

class ExamAttempt(Base):
    __tablename__ = "exam_attempts"
    id          = Column(Integer, primary_key=True)
    exam_id     = Column(Integer, index=True)
    student_id  = Column(Integer, index=True)
    student_name= Column(String(120), nullable=True)
    status      = Column(String(20), default="pending")  # pending | grading | graded
    answer_image_b64 = Column(_BIGTEXT, nullable=True)   # handwritten upload
    mcq_answers = Column(JSON, nullable=True)            # {q_no: selected}
    attempted   = Column(JSON, nullable=True)            # [q_no] student says they attempted
    skipped     = Column(JSON, nullable=True)            # [q_no] student says they skipped
    total_awarded = Column(Float, default=0)
    overall_feedback = Column(Text, nullable=True)
    verdict     = Column(String(40), nullable=True)
    submitted_at= Column(DateTime, default=func.now())
    graded_at   = Column(DateTime, nullable=True)
    reupload_allowed = Column(Boolean, default=False)   # teacher ne is single student ko dubara upload allow kiya
    reupload_remark  = Column(Text, nullable=True)      # teacher ka reason — student ko test + notification me dikhta hai
    view_lang    = Column(String(8), nullable=True)     # student ne attempt ke time jo language chuni (en|hi|hg) -> result usi me

class ExamSession(Base):
    """Server-authoritative timer for a PORTAL (logged-in student) test (Phase 6).
    Non-scheduled test ka timer ab server se — reload/incognito/dusre device pe reset nahi hota;
    time khatam hone par auto-submit. Ek (exam_id, student_id) ka ek session.
    Scheduled test ke liye expires_at = global window end (scheduled_at + duration)."""
    __tablename__ = "exam_sessions"
    id            = Column(Integer, primary_key=True)
    exam_id       = Column(Integer, index=True)
    student_id    = Column(Integer, index=True)
    started_at    = Column(DateTime)                 # server IST wall-clock jab student ne test khola
    expires_at    = Column(DateTime, nullable=True)  # deadline (NULL = untimed)
    duration_min  = Column(Integer, default=0)       # start ke waqt ka snapshot
    answers       = Column(JSON, nullable=True)      # autosave: q_no -> selected option (refresh pe wapas)
    submitted     = Column(Boolean, default=False)
    created_at    = Column(DateTime, default=func.now())
    updated_at    = Column(DateTime, default=func.now())


class ExamResult(Base):
    __tablename__ = "exam_results"
    id          = Column(Integer, primary_key=True)
    attempt_id  = Column(Integer, index=True)
    q_no        = Column(Integer)
    marks_awarded = Column(Float, default=0)
    max_marks   = Column(Integer, default=1)
    remark      = Column(Text, nullable=True)


# ============================================================
#  SMART LECTURE VERIFICATION SYSTEM
# ============================================================
class Lecture(Base):
    """A lecture report a teacher publishes after teaching (in the MVC App).
    Optionally linked to a timetable entry, but can be standalone too."""
    __tablename__ = "lectures"
    id            = Column(Integer, primary_key=True)
    teacher_id    = Column(Integer, index=True)
    teacher_name  = Column(String(120), nullable=True)
    subject       = Column(String(80), index=True)
    class_level   = Column(String(5), nullable=True)     # "10" | "12"
    chapter       = Column(String(200), nullable=True)
    part          = Column(String(200), nullable=True)
    title         = Column(String(240))
    timetable_entry_id = Column(Integer, nullable=True, index=True)  # optional link
    lecture_date  = Column(Date, nullable=True)
    # report body
    summary       = Column(Text, nullable=True)
    homework      = Column(Text, nullable=True)
    pdf_b64       = Column(_BIGTEXT, nullable=True)
    pdf_filename  = Column(String(200), nullable=True)
    dpp_b64       = Column(_BIGTEXT, nullable=True)
    dpp_filename  = Column(String(200), nullable=True)
    is_active     = Column(Boolean, default=True)
    created_at    = Column(DateTime, default=func.now())


class LectureQuestion(Base):
    """Mandatory verification question(s) attached to a lecture. A random one is
    shown to the student when they try to mark the lecture done."""
    __tablename__ = "lecture_questions"
    id            = Column(Integer, primary_key=True)
    lecture_id    = Column(Integer, index=True)
    qtype         = Column(String(20))   # mcq | image_mcq | numerical | fill_blank | true_false
    question      = Column(Text)
    question_hi   = Column(Text, nullable=True)
    image_b64     = Column(_BIGTEXT, nullable=True)          # optional question image
    options       = Column(JSON, nullable=True)             # ["a","b","c","d"] for mcq
    options_hi    = Column(JSON, nullable=True)
    option_images = Column(JSON, nullable=True)             # [b64,...] for image_mcq
    correct       = Column(Text)         # correct option text / numeric / blank / "true"/"false"
    tolerance     = Column(Float, nullable=True)            # numerical answer tolerance
    created_at    = Column(DateTime, default=func.now())


class LectureVerification(Base):
    """One row per (student, lecture): tracks verification state, attempts and cooldown."""
    __tablename__ = "lecture_verifications"
    id            = Column(Integer, primary_key=True)
    lecture_id    = Column(Integer, index=True)
    student_id    = Column(Integer, index=True)
    status        = Column(String(16), default="pending")   # pending | verified
    attempts      = Column(Integer, default=0)
    last_attempt  = Column(DateTime, nullable=True)
    cooldown_until= Column(DateTime, nullable=True)
    verified_at   = Column(DateTime, nullable=True)
    xp_awarded    = Column(Integer, default=0)


class StudentStats(Base):
    """Gamification + streak state per student (single row each)."""
    __tablename__ = "student_stats"
    id            = Column(Integer, primary_key=True)
    student_id    = Column(Integer, unique=True, index=True)
    xp            = Column(Integer, default=0)
    streak        = Column(Integer, default=0)          # current consecutive-day streak
    best_streak   = Column(Integer, default=0)
    last_active_day = Column(Date, nullable=True)
    badges        = Column(JSON, nullable=True)          # ["first_verify","week_streak",...]
    prev_rank     = Column(Integer, nullable=True)       # for rank-movement tracker
    updated_at    = Column(DateTime, default=func.now(), onupdate=func.now())


class UserSession(Base):
    """One row per login. Powers: live users (students AND teachers), what page
    they are on right now, how many times they have logged in, and who has never
    logged in at all."""
    __tablename__ = "user_sessions"
    id           = Column(Integer, primary_key=True)
    user_id      = Column(Integer, index=True)
    role         = Column(String(30), index=True)     # student | teacher | admin | production_manager | editor | youtuber | graphics
    started_at   = Column(DateTime, default=func.now(), index=True)
    last_seen    = Column(DateTime, default=func.now(), index=True)
    last_active  = Column(DateTime, nullable=True, index=True)  # last time the client reported ACTIVE (tab focused + interacting) — "live" uses this, not just an open tab
    current_page = Column(String(40), nullable=True)  # which section they are on
    ip           = Column(String(45), nullable=True)
    ended_at     = Column(DateTime, nullable=True, index=True)  # set on explicit logout -> session closed, no reuse, drops off live, fresh started_at next login


class ActivityLog(Base):
    """Lightweight per-student activity feed + consistency-calendar source."""
    __tablename__ = "activity_logs"
    id            = Column(Integer, primary_key=True)
    student_id    = Column(Integer, index=True)
    kind          = Column(String(24))    # lecture | dpp | test | doubt | material | xp
    text          = Column(String(240))
    xp            = Column(Integer, default=0)
    day           = Column(Date, index=True)
    created_at    = Column(DateTime, default=func.now())

class SessionDeadline(Base):
    """Batch/subject-wise session end date. Timetable is auto-shifted only up to
    this date; beyond it the teacher is asked to use an extra weekday instead.
    scope: 'global' | 'batch' | 'subject'
      global  -> key = ''            (fallback for everything)
      batch   -> key = 'Lakshya Science'
      subject -> key = 'Physics'     (optionally 'Physics|12')
    """
    __tablename__ = "session_deadlines"

    id       = Column(Integer, primary_key=True)
    scope    = Column(String(20), default="global")
    key      = Column(String(120), default="")
    end_date = Column(Date, nullable=False)
    note     = Column(String(200), nullable=True)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

class AppReview(Base):
    """Student app reviews — pehle admin approval, phir Play Store prompt.
    status: pending -> approved | resolved (issue fix karke dobara likhne ko bola)"""
    __tablename__ = "app_reviews"

    id          = Column(Integer, primary_key=True)
    student_id  = Column(Integer, ForeignKey("student_profiles.id"))
    rating      = Column(Integer, default=5)          # 1-5 stars
    review      = Column(Text)
    status      = Column(String(20), default="pending")   # pending|approved|resolved
    admin_note  = Column(Text, nullable=True)
    created_at  = Column(DateTime, server_default=func.now())
    reviewed_at = Column(DateTime, nullable=True)

    student = relationship("StudentProfile")


# =============================================
# TEACHER ATTENDANCE (punch in / punch out)
# =============================================
class TeacherAttendance(Base):
    """Ek row = ek teacher ka ek din. Pehla Punch In aur aakhri Punch Out
    store hota hai. Times IST me save hoti hain (server UTC ho to bhi)."""
    __tablename__ = "teacher_attendance"

    id         = Column(Integer, primary_key=True)
    teacher_id = Column(Integer, ForeignKey("teacher_profiles.id"), index=True)
    att_date   = Column(Date, index=True)
    punch_in   = Column(DateTime, nullable=True)
    punch_out  = Column(DateTime, nullable=True)
    # geofence: punch kahan se hua (office se kitne meter door)
    in_lat     = Column(Float, nullable=True)
    in_lng     = Column(Float, nullable=True)
    in_dist    = Column(Integer, nullable=True)    # meters from office at punch-in
    in_office  = Column(String(80), nullable=True) # kaunse branch se punch-in
    out_lat    = Column(Float, nullable=True)
    out_lng    = Column(Float, nullable=True)
    out_dist   = Column(Integer, nullable=True)
    out_office = Column(String(80), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    teacher = relationship("TeacherProfile")


class TeacherWorkPolicy(Base):
    """Per-teacher smart work-timing policy (admin set karta hai).
    work_type: full_time (lunch break working hours me count nahi hota) | part_time.
    mode: fixed (entry/exit time pakka) | hours (sirf daily hours, timing free) |
          flexible (minimum 1 hour — poori tarah free).
    Net working hours = punch gap - break_minutes (sirf full_time me).
    Present = net >= required_hours; usse kam (par punch complete) = Present (Short).
    Extra hours sirf display ke liye hain — unka koi extra payout nahi."""
    __tablename__ = "teacher_work_policies"

    id             = Column(Integer, primary_key=True)
    teacher_id     = Column(Integer, ForeignKey("teacher_profiles.id"), unique=True, index=True)
    work_type      = Column(String(12), default="full_time")   # full_time | part_time
    mode           = Column(String(12), default="hours")       # fixed | hours | flexible
    required_hours = Column(Float, default=8.0)                # assigned net hours/day
    entry_time     = Column(String(5), default="")             # "09:30" (fixed mode)
    exit_time      = Column(String(5), default="")             # "18:30" (fixed mode)
    break_minutes  = Column(Integer, default=0)                # lunch break (full_time only)
    disabled       = Column(Boolean, default=False)            # v101: attendance off — target only (punch doosre app pe)
    updated_at     = Column(DateTime, nullable=True)

    teacher = relationship("TeacherProfile")


class TeacherLeave(Base):
    """Teacher ka leave request: start-end date + reason. Admin approve/reject karta hai.
    Approved leave absent ki jagah 'Leave' count hoti hai; bina approval ki chhutti = AB."""
    __tablename__ = "teacher_leaves"

    id           = Column(Integer, primary_key=True)
    teacher_id   = Column(Integer, ForeignKey("teacher_profiles.id"), index=True)
    start_date   = Column(Date, index=True)
    end_date     = Column(Date, index=True)
    leave_type   = Column(String(30), default="full")   # full | half
    reason       = Column(Text, default="")
    status       = Column(String(20), default="pending", index=True)  # pending | approved | rejected
    paid         = Column(Boolean, default=False)       # v86: admin approve karte waqt choose karta hai — paid leave pe salary deduction NAHI
    admin_remark = Column(Text, default="")
    reviewed_at  = Column(DateTime, nullable=True)
    created_at   = Column(DateTime, server_default=func.now())

    teacher = relationship("TeacherProfile")

# =============================================
# APP SETTINGS (office location etc. key-value)
# =============================================
class AppSetting(Base):
    __tablename__ = "app_settings"

    key   = Column(String(50), primary_key=True)
    value = Column(Text, nullable=True)


class TeacherActivity(Base):
    """Teacher ke portal actions ka log — timetable timing change, class/part delete,
    reschedule request. Admin/teacher dekh sakte hain; performance context me count."""
    __tablename__ = "teacher_activity"

    id         = Column(Integer, primary_key=True)
    teacher_id = Column(Integer, index=True)
    action     = Column(String(30))                 # timing_change | class_edit | class_delete | reschedule_request
    subject    = Column(String(120), default="")
    chapter    = Column(String(250), default="")
    detail     = Column(Text, default="")
    created_at = Column(DateTime, default=func.now())


# =============================================
# TEACHER CONTRACT (appointment letter + payout rules)
# =============================================
class TeacherContract(Base):
    """Appointment letter ka data + payout ke base rules. Teacher pehli baar
    portal kholte hi letter accept karta hai (typed digital signature)."""
    __tablename__ = "teacher_contracts"

    id             = Column(Integer, primary_key=True)
    teacher_id     = Column(Integer, ForeignKey("teacher_profiles.id"), unique=True, index=True)
    designation    = Column(String(120), default="Subject Teacher")
    joining_date   = Column(Date, nullable=True)
    base_salary    = Column(Integer, default=0)    # monthly INR
    allowances     = Column(Integer, default=0)    # fixed monthly allowances INR
    working_days   = Column(Integer, default=26)   # payable working days per month
    rules_text     = Column(Text, nullable=True)   # one rule per line; letter + payout page dono me dikhta hai
    # salary breakup (Faculty Service Agreement Table A-0 ke % se auto-computed)
    basic            = Column(Integer, nullable=True)
    hra              = Column(Integer, nullable=True)
    conveyance       = Column(Integer, nullable=True)
    medical          = Column(Integer, nullable=True)
    lta              = Column(Integer, nullable=True)
    special_allowance = Column(Integer, nullable=True)
    accepted       = Column(Boolean, default=False)
    accepted_at    = Column(DateTime, nullable=True)
    signature_name = Column(String(120), nullable=True)
    created_at     = Column(DateTime, server_default=func.now())
    updated_at     = Column(DateTime, server_default=func.now(), onupdate=func.now())

    teacher = relationship("TeacherProfile")

# =============================================
# PERFORMANCE PAYOUT (monthly task-based salary, 1 Aug 2026 se)
# =============================================
class PayoutTemplate(Base):
    """Teacher ki monthly responsibilities ka template: har category ka target
    aur salary-weight (%). Admin edit karta hai; har mahine yahi se compute hota.
    source='auto' -> portal ka data khud count hota hai (classes, dpp, tests...);
    source='manual' -> teacher mark karta hai, admin approve karta hai."""
    __tablename__ = "payout_templates"

    id         = Column(Integer, primary_key=True)
    teacher_id = Column(Integer, ForeignKey("teacher_profiles.id"), index=True)
    key        = Column(String(30))          # live_class | dpp | test | doubt | content | oneshot | rapid | ytlive | shorts | promo | crash | tandav
    label      = Column(String(80))
    target     = Column(Integer, default=0)  # monthly target count (0 = category off)
    weight_pct = Column(Float, default=0)    # salary ka kitna % is category pe
    source     = Column(String(10), default="manual")  # auto | manual
    sort       = Column(Integer, default=0)

    teacher = relationship("TeacherProfile")


class PayoutTask(Base):
    """Ek kaam ki entry. Manual categories me teacher 'done' mark karta hai aur
    admin approve karta hai. status: pending | approved | rejected | missed.
    done_date us din ki hoti hai jab kaam HUA - wahi decide karta hai ki kaunse
    mahine me count hoga (policy rule 2/3). 'missed' + ref_id = auto category ka
    exception (jaise scheduled class nahi hui)."""
    __tablename__ = "payout_tasks"

    id          = Column(Integer, primary_key=True)
    teacher_id  = Column(Integer, ForeignKey("teacher_profiles.id"), index=True)
    month       = Column(String(7), index=True)     # "2026-08" - jis month ke target ka hissa
    key         = Column(String(30))
    title       = Column(String(200))
    status      = Column(String(20), default="pending")
    ref_id      = Column(Integer, nullable=True)
    done_date   = Column(Date, nullable=True)
    note        = Column(String(300), nullable=True)
    approved_by = Column(String(120), nullable=True)
    approved_at = Column(DateTime, nullable=True)
    created_at  = Column(DateTime, server_default=func.now())

    teacher = relationship("TeacherProfile")


class PayoutMonth(Base):
    """Month-end finalize/paid record. Finalize karte hi us waqt ka poora
    calculation snapshot freeze ho jaata hai (baad me data badle to bhi record
    nahi badalta)."""
    __tablename__ = "payout_months"

    id           = Column(Integer, primary_key=True)
    teacher_id   = Column(Integer, ForeignKey("teacher_profiles.id"), index=True)
    month        = Column(String(7), index=True)
    # lifecycle: finalized -> in_progress -> credited -> receipt_confirmed
    # (purana "paid" = credited ke barabar treat hota hai — backward compatible)
    status       = Column(String(20), default="finalized")
    snapshot     = Column(Text, nullable=True)              # JS
    leave_days   = Column(Integer, default=0)               # contract mode: admin-entered leave for the month
    reviewed     = Column(Boolean, default=False)           # contract mode: admin has reviewed & releasedON of full breakdown
    finalized_at = Column(DateTime, nullable=True)
    in_progress_at = Column(DateTime, nullable=True)
    paid_at      = Column(DateTime, nullable=True)          # = credited_at
    receipt_confirmed_at = Column(DateTime, nullable=True)  # teacher ne receive confirm kiya
    pay_ref      = Column(String(120), nullable=True)       # payment reference / note (optional)
    created_at   = Column(DateTime, server_default=func.now())

    teacher = relationship("TeacherProfile")


# =============================================
# PAYOUT ADJUSTMENT (manual extra / bonus / deduction per month)
# =============================================
class PayoutAdjustment(Base):
    __tablename__ = "payout_adjustments"

    id         = Column(Integer, primary_key=True)
    teacher_id = Column(Integer, ForeignKey("teacher_profiles.id"), index=True)
    month      = Column(String(7), index=True)        # "2026-07"
    kind       = Column(String(20), default="bonus")  # extra | bonus | deduction
    amount     = Column(Integer, default=0)           # INR
    note       = Column(String(200), nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    teacher = relationship("TeacherProfile")


# =============================================
# TEACHER PAY CONFIG (v80 earnings model — per-teacher editable pay structure)
# =============================================
class TeacherPayConfig(Base):
    """Per-teacher pay structure + monthly content targets (admin editable).
    Defaults mirror the appointment-letter model: max potential 25,000 of which
    the class-conduct retainer (15,000) is 60%."""
    __tablename__ = "teacher_pay_configs"

    id               = Column(Integer, primary_key=True)
    teacher_id       = Column(Integer, ForeignKey("teacher_profiles.id"), unique=True, index=True)
    class_retainer   = Column(Integer, default=15000)   # 60% of max potential
    class_quality    = Column(Integer, default=1000)
    notes_dpp        = Column(Integer, default=2000)    # notes 40% + dpp 40% + tests 20%
    doubt_resolution = Column(Integer, default=1000)
    project_delivery = Column(Integer, default=6000)    # tasks 50% + content 50%
    tests_target     = Column(Integer, default=4)
    videos_target    = Column(Integer, default=8)
    live_target      = Column(Integer, default=4)
    shorts_target    = Column(Integer, default=8)
    # v95: target names editable + admin custom extra targets (display-only)
    target_labels    = Column(JSON, nullable=True)   # {"tests": "Weekly Tests", ...}
    custom_targets   = Column(JSON, nullable=True)   # [{"name": "Revision Sheets", "count": 10}]
    designation      = Column(String(120), default="")
    department       = Column(String(120), default="")
    employee_code    = Column(String(40), default="")
    bank_name        = Column(String(120), default="")
    account_no       = Column(String(60), default="")
    ifsc             = Column(String(20), default="")
    # ---- Contract / task-based payout mode (admin-configurable, per teacher) ----
    # payout_mode: "standard" (performance components) | "contract" (task + project based)
    payout_mode      = Column(String(20), default="standard")
    contract_base    = Column(Integer, default=0)     # fixed base amount (retainer) for contract mode
    task_rate        = Column(Integer, default=0)     # rupees earned per on-time task/video
    project_rate     = Column(Integer, default=0)     # rupees earned per completed project
    delay_relax      = Column(Integer, default=0)     # delayed tasks allowed before deduction starts
    delay_deduct     = Column(Integer, default=0)     # rupees deducted per delayed task beyond relax
    reject_relax     = Column(Integer, default=0)     # rejected tasks allowed before deduction starts
    reject_deduct    = Column(Integer, default=0)     # rupees deducted per rejection beyond relax
    working_days     = Column(Integer, default=26)    # working days/month — used for per-day leave deduction
    contract_notes   = Column(String(600), default="")  # extra free-text terms for the contract letter
    updated_at       = Column(DateTime, default=func.now(), onupdate=func.now())

    teacher = relationship("TeacherProfile")


# =============================================
# SECURE PAYOUT ACCESS (passcode gate for the Admin Payout / Payroll module)
# =============================================
class PayoutAccess(Base):
    """Single-row table: the org's Payout passcode (hashed, server-side only) plus a
    verify number for 'forgot' reset and brute-force lockout state. Set ONCE by one
    admin; after that nobody can change it except via forgot-with-correct-number.
    Passcode is NEVER stored in plaintext or sent to the frontend."""
    __tablename__ = "payout_access"

    id             = Column(Integer, primary_key=True)   # always 1 (single row)
    passcode_hash  = Column(String(255), nullable=True)  # bcrypt hash — never plaintext
    verify_phone   = Column(String(20), default="")      # forgot-reset verification number
    set_by         = Column(Integer, nullable=True)      # admin user id who set it
    set_at         = Column(DateTime, nullable=True)
    failed_attempts = Column(Integer, default=0)         # consecutive wrong tries
    locked_until   = Column(DateTime, nullable=True)     # temp lockout after too many fails
    updated_at     = Column(DateTime, default=func.now(), onupdate=func.now())
    # ---- biometric (WebAuthn) fallback: passcode ke saath extra unlock (additive) ----
    webauthn_creds = Column(Text, nullable=True)         # JSON list of {id, pk, sc} (base64url)
    reg_challenge  = Column(String(255), nullable=True)  # temp during device registration
    auth_challenge = Column(String(255), nullable=True)  # temp during biometric unlock


# =============================================
# DEDUCTION REVIEW LIFECYCLE  (spec V3 — deductions ke liye review + dispute flow)
# =============================================
class DeductionReview(Base):
    """Deduction jo seedha nahi katti — pehle review hoti hai. Flow:
       admin propose (reviewing) -> teacher chahe to Raise Issue (issue_raised)
       -> admin Approve / Reject / Modify -> finalized (ya rejected).
    Sirf FINALIZED (final_amount > 0) deductions payout se ghatit hoti hain.
    Ye PayoutAdjustment se ALAG channel hai — purane bonus/adjustments untouched."""
    __tablename__ = "deduction_reviews"

    id            = Column(Integer, primary_key=True)
    teacher_id    = Column(Integer, ForeignKey("teacher_profiles.id"), index=True)
    month         = Column(String(7), index=True)             # "2026-08"
    category      = Column(String(40), default="manual")      # manual|class_delay|doubt_sla|notes_delay|reschedule|task_delay
    amount        = Column(Integer, default=0)                # proposed INR
    final_amount  = Column(Integer, nullable=True)            # approve/modify ke baad; reject=0
    reason        = Column(String(300), default="")
    status        = Column(String(20), default="reviewing", index=True)  # reviewing|issue_raised|finalized|rejected
    created_by    = Column(Integer, nullable=True)            # admin user id (ya null=system)
    created_at    = Column(DateTime, server_default=func.now())
    issue_text    = Column(Text, nullable=True)               # teacher ka dispute
    issue_at      = Column(DateTime, nullable=True)
    admin_response = Column(Text, nullable=True)              # admin ka note (resolve par)
    resolved_by   = Column(Integer, nullable=True)
    resolved_at   = Column(DateTime, nullable=True)

    teacher = relationship("TeacherProfile")


class PayoutAudit(Base):
    """Immutable append-only audit trail (spec V3). Sirf INSERT — koi update/delete
    endpoint nahi. Har payout action (deduction propose/dispute/resolve, passcode set,
    salary lifecycle) yahan log hota hai — poora traceable."""
    __tablename__ = "payout_audit"

    id          = Column(Integer, primary_key=True)
    entity_type = Column(String(40), index=True)     # deduction_review | payout_access | payout_month | ...
    entity_id   = Column(Integer, index=True, nullable=True)
    teacher_id  = Column(Integer, index=True, nullable=True)
    month       = Column(String(7), index=True, nullable=True)
    action      = Column(String(40))                 # created|issue_raised|approved|rejected|modified|finalized
    actor_id    = Column(Integer, nullable=True)
    actor_role  = Column(String(20), default="")     # admin|teacher|system
    detail      = Column(Text, nullable=True)        # readable summary + amounts
    created_at  = Column(DateTime, server_default=func.now())


# =============================================
# DYNAMIC INCENTIVE ENGINE (spec Part 76-120) — generic, configurable, versioned
# =============================================
class IncentiveRule(Base):
    """Admin-defined incentive rule. Views is just the first metric — same engine
    handles any metric. Editing creates a NEW version (history frozen)."""
    __tablename__ = "incentive_rules"

    id             = Column(Integer, primary_key=True)
    name           = Column(String(120), default="")
    description    = Column(String(400), default="")
    metric         = Column(String(40), default="video_views")   # video_views | per AUTO/MANUAL metric keys
    calc_type      = Column(String(20), default="per_unit")       # fixed|per_unit|tiered|percentage|threshold_bonus|milestone
    period         = Column(String(20), default="monthly")        # monthly (session/per_video future)
    # calculation params (jitne relevant hon us calc_type ke liye)
    min_threshold  = Column(Float, default=0)
    unit_size      = Column(Float, default=0)
    unit_reward    = Column(Float, default=0)
    tiers          = Column(JSON, nullable=True)                  # [{min,max,reward}]
    percentage     = Column(Float, default=0)
    target_value   = Column(Float, default=0)
    target_reward  = Column(Float, default=0)
    max_reward     = Column(Float, default=0)                     # per-rule monthly cap (0=none)
    # eligibility
    eligibility_type = Column(String(20), default="all")          # all|teachers|subjects
    eligibility_ids  = Column(JSON, nullable=True)                # list of teacher ids OR subject names
    stacking       = Column(String(10), default="allow")          # allow|none|highest
    review_mode    = Column(String(10), default="review")         # review|auto
    status         = Column(String(10), default="draft", index=True)  # draft|active|inactive
    version        = Column(Integer, default=1)
    parent_id      = Column(Integer, nullable=True, index=True)   # versioning chain
    effective_from = Column(String(7), default="")                # "2026-08" (inclusive)
    effective_until= Column(String(7), default="")                # "2026-08" (inclusive; "" = open)
    created_by     = Column(Integer, nullable=True)
    created_at     = Column(DateTime, server_default=func.now())
    updated_at     = Column(DateTime, default=func.now(), onupdate=func.now())


class IncentiveMetricValue(Base):
    """Un metrics ke liye jinka portal me auto source nahi (views/watch-time/custom):
    admin/analytics controlled value per teacher/metric/month. Duplicate se bachne ke
    liye (teacher, metric, period) unique treat hota hai."""
    __tablename__ = "incentive_metric_values"

    id         = Column(Integer, primary_key=True)
    teacher_id = Column(Integer, ForeignKey("teacher_profiles.id"), index=True)
    metric     = Column(String(40), index=True)
    period     = Column(String(7), index=True)        # "2026-08"
    value      = Column(Float, default=0)
    source     = Column(String(20), default="manual") # manual|analytics|import
    status     = Column(String(20), default="available")  # available|analytics_pending
    note       = Column(String(200), nullable=True)
    created_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())


class IncentiveLedger(Base):
    """Har earned incentive ka record. Idempotent: (rule_id, teacher_id, period)
    unique (manual entries alag). Sirf APPROVED/INCLUDED payroll me jaate hain."""
    __tablename__ = "incentive_ledger"

    id            = Column(Integer, primary_key=True)
    rule_id       = Column(Integer, index=True, nullable=True)     # null = manual incentive
    rule_version  = Column(Integer, default=1)
    rule_name     = Column(String(120), default="")
    teacher_id    = Column(Integer, ForeignKey("teacher_profiles.id"), index=True)
    period        = Column(String(7), index=True)                 # "2026-08"
    metric        = Column(String(40), default="")
    metric_value  = Column(Float, default=0)
    calculated_reward = Column(Integer, default=0)
    final_reward  = Column(Integer, default=0)                    # after approve/adjust
    status        = Column(String(24), default="pending_review", index=True)
    # calculating|pending_review|approved|included_in_payroll|paid|disputed|rejected|analytics_pending|manual_adjustment
    explain       = Column(String(300), default="")
    is_manual     = Column(Boolean, default=False)
    reason        = Column(String(300), nullable=True)            # manual reason
    reference     = Column(String(200), nullable=True)            # manual reference/evidence
    created_at    = Column(DateTime, server_default=func.now())
    approved_at   = Column(DateTime, nullable=True)
    approved_by   = Column(Integer, nullable=True)
    paid_at       = Column(DateTime, nullable=True)


# ===== NIOS SYLLABUS TRACKER =====
class SyllabusOverride(Base):
    """Admin edited syllabus for one subject. Overrides the built in seed data."""
    __tablename__ = "syllabus_overrides"
    id          = Column(Integer, primary_key=True)
    class_level = Column(String(5), index=True)
    code        = Column(String(20), index=True)
    payload     = Column(_BIGTEXT)                 # JSON: name, marks, expected, modules
    updated_at  = Column(DateTime, default=func.now(), onupdate=func.now())


class SyllabusHidden(Base):
    """Subjects removed from the tracker by admin."""
    __tablename__ = "syllabus_hidden"
    id          = Column(Integer, primary_key=True)
    class_level = Column(String(5), index=True)
    code        = Column(String(20), index=True)


class ChapterPlan(Base):
    """One student's chapter selection for one subject."""
    __tablename__ = "chapter_plans"
    id                = Column(Integer, primary_key=True)
    student_id        = Column(Integer, ForeignKey("student_profiles.id"), index=True)
    subject_code      = Column(String(20), index=True)
    selected          = Column(Text)               # JSON list of lesson numbers
    done              = Column(Text)               # JSON list of lesson numbers
    tma_assumed       = Column(Float, nullable=True)
    practical_assumed = Column(Float, nullable=True)
    updated_at        = Column(DateTime, default=func.now(), onupdate=func.now())


# =====================================================================
# PRODUCTION ECOSYSTEM (v-prod) — YouTubers, Editors, Graphics, PM
# Additive models. Existing Teacher/Student/Admin untouched.
# =====================================================================

class YouTuberProfile(Base):
    """Independent content creator (e.g. Manish Verma, Zeba Ma'am).
    NOT an academic teacher — never enters teacher performance/ranking."""
    __tablename__ = "youtuber_profiles"

    id                = Column(Integer, primary_key=True)
    user_id           = Column(Integer, ForeignKey("users.id"), unique=True, index=True)
    approval_required = Column(Boolean, default=True)   # default PM-approval mode (per-video override on task)
    monthly_target    = Column(Integer, default=0)      # per-youtuber monthly video target (0 = none)
    photo_b64         = Column(_PHOTO, nullable=True)
    phone             = Column(String(15), default="")
    channels          = Column(Text, default="")        # JSON list of channel names/ids (optional)
    notes             = Column(Text, default="")
    plain_password    = Column(String(255), nullable=True)
    is_active         = Column(Boolean, default=True)
    created_at        = Column(DateTime, default=func.now())

    user = relationship("User", foreign_keys=[user_id])


class ProductionStaffProfile(Base):
    """Editor / Graphics / Production Manager profile (shared table, staff_role discriminates).
    Kept separate from TeacherProfile so these users never touch academic systems."""
    __tablename__ = "production_staff_profiles"

    id                  = Column(Integer, primary_key=True)
    user_id             = Column(Integer, ForeignKey("users.id"), unique=True, index=True)
    staff_role          = Column(String(20), index=True)   # editor | graphics | production_manager
    photo_b64           = Column(_PHOTO, nullable=True)
    phone               = Column(String(15), default="")
    recommended_load    = Column(Integer, default=5)       # workload intelligence: recommended active tasks
    rank1_since         = Column(DateTime, nullable=True)   # streak start when this person is rank #1 (§23)
    rank_appreciated_at = Column(DateTime, nullable=True)   # last streak appreciation sent
    skills              = Column(Text, default="")         # JSON/text — e.g. long, shorts, reels
    # ---- performance engine (perf §4/§36): editor work specialization + monthly targets ----
    editor_specialization = Column(String(12), default="")  # long | short | hybrid ('' => inferred/hybrid)
    target_long         = Column(Integer, nullable=True)    # monthly long-video output target (editor)
    target_short        = Column(Integer, nullable=True)    # monthly short/reel output target (editor)
    target_thumbnails   = Column(Integer, nullable=True)    # monthly thumbnail target (graphics)
    notes               = Column(Text, default="")
    # Compensation arrangement (project-based editor payout). Existing/backfilled rows => SALARIED.
    # SALARIED editors keep their current portal/performance; only PROJECT_BASED get the new finance.
    compensation_type   = Column(String(16), default="SALARIED", index=True)  # SALARIED | PROJECT_BASED
    earnings_passcode_hash = Column(String(255), default="")  # editor's self-set lock for My Earnings (project-based)
    plain_password      = Column(String(255), nullable=True)
    is_active           = Column(Boolean, default=True)
    created_at          = Column(DateTime, default=func.now())

    user = relationship("User", foreign_keys=[user_id])


class ProductionRankSnapshot(Base):
    """Persistent daily rank/score snapshot per editor/graphics per category (perf §21).
    Rank MOVEMENT is derived from these snapshots, never from frontend state.
    Idempotent: at most one row per (staff_id, category, snapshot_date)."""
    __tablename__ = "production_rank_snapshots"

    id           = Column(Integer, primary_key=True)
    staff_id     = Column(Integer, index=True)              # production_staff_profiles.id
    staff_role   = Column(String(20), default="")           # editor | graphics
    category     = Column(String(20), index=True)           # editor_long | editor_short | graphics
    period       = Column(String(7), index=True)            # YYYY-MM
    snapshot_date = Column(Date, index=True)
    rank         = Column(Integer, nullable=True)
    score        = Column(Float, nullable=True)
    total_ranked = Column(Integer, nullable=True)
    created_at   = Column(DateTime, default=func.now())


class EditingSession(Base):
    """Real active editing sessions — total ACTIVE time excludes paused/idle gaps."""
    __tablename__ = "editing_sessions"

    id               = Column(Integer, primary_key=True)
    task_id          = Column(Integer, ForeignKey("video_tasks.id"), index=True)
    editor_id        = Column(Integer, ForeignKey("production_staff_profiles.id"), index=True)
    started_at       = Column(DateTime, default=func.now())
    ended_at         = Column(DateTime, nullable=True)     # NULL = currently running
    duration_seconds = Column(Integer, default=0)          # filled when the session ends
    note             = Column(String(300), default="")


# ===== Project-based editor compensation — rate plan (Phase 3) =====
# Confidential finance. Amounts are INTEGER MINOR UNITS (paise). SALARIED editors never use these.
class EditorCompensationAgreement(Base):
    """One editor's private rate agreement (versioned). draft -> active -> archived."""
    __tablename__ = "editor_comp_agreements"
    id             = Column(Integer, primary_key=True)
    staff_id       = Column(Integer, ForeignKey("production_staff_profiles.id"), index=True)
    currency       = Column(String(8), default="INR")
    version        = Column(Integer, default=1)
    state          = Column(String(12), default="draft")   # draft | active | archived
    effective_from = Column(DateTime, nullable=True)
    effective_to   = Column(DateTime, nullable=True)
    notes          = Column(Text, default="")
    created_by     = Column(Integer, nullable=True)         # admin user id
    created_at     = Column(DateTime, default=func.now())
    published_at   = Column(DateTime, nullable=True)
    updated_at     = Column(DateTime, default=func.now(), onupdate=func.now())  # last edit (plan or its rules)


class EditorRateRule(Base):
    """A single billing rule inside an agreement. Money in paise (amount_minor)."""
    __tablename__ = "editor_rate_rules"
    id                   = Column(Integer, primary_key=True)
    agreement_id         = Column(Integer, ForeignKey("editor_comp_agreements.id"), index=True)
    order_index          = Column(Integer, default=0)
    label                = Column(String(40), default="")
    video_type           = Column(String(60), default="")    # Update | Teaser | Interview | ...
    editing_type         = Column(String(80), default="")    # Full Editing | Normal Editing with Intro. | ...
    duration_min_seconds = Column(Integer, nullable=True)    # inclusive lower bound
    duration_max_seconds = Column(Integer, nullable=True)    # inclusive upper bound
    pricing_strategy     = Column(String(30), default="FIXED_BY_DURATION_BAND")
    amount_minor         = Column(Integer, default=0)        # paise (fixed fee, or per-minute rate)
    is_urgent            = Column(Boolean, default=False)
    days_required        = Column(String(40), default="")    # display note e.g. "4 Days"
    active               = Column(Boolean, default=True)     # False = archived (never hard-delete if used)
    created_at           = Column(DateTime, default=func.now())


class EditorEngagement(Base):
    """Stable per-work financial engagement for a PROJECT_BASED editor. One per (staff, source).
    Freezes the agreement version at engagement time so a later rate change can't silently reprice."""
    __tablename__ = "editor_engagements"
    id                = Column(Integer, primary_key=True)
    staff_id          = Column(Integer, ForeignKey("production_staff_profiles.id"), index=True)
    source_kind       = Column(String(20), index=True)       # NORMAL_TASK | PROJECT_CHAPTER
    source_id         = Column(Integer, index=True)          # task id OR chapter id (qualified by source_kind)
    agreement_id      = Column(Integer, nullable=True)       # locked agreement version
    agreement_version = Column(Integer, nullable=True)
    is_urgent         = Column(Boolean, default=False)
    deadline_at       = Column(DateTime, nullable=True)
    project_title     = Column(String(200), default="")
    source_title      = Column(String(200), default="")
    created_at        = Column(DateTime, default=func.now())


class EditorWorkSubmission(Base):
    """Each submitted/corrected edit under an engagement (history-preserving). Not a new charge."""
    __tablename__ = "editor_work_submissions"
    id                  = Column(Integer, primary_key=True)
    engagement_id       = Column(Integer, ForeignKey("editor_engagements.id"), index=True)
    revision            = Column(Integer, default=1)
    edited_link         = Column(Text, default="")
    final_output_seconds = Column(Integer, nullable=True)
    video_type          = Column(String(60), default="")
    editing_type        = Column(String(80), default="")
    is_urgent           = Column(Boolean, default=False)
    created_at          = Column(DateTime, default=func.now())


class EditorEarning(Base):
    """One base charge per engagement (unique). Holds the private estimate + lifecycle states.
    Resubmission / link correction updates THIS row (no second full fee)."""
    __tablename__ = "editor_earnings"
    id                  = Column(Integer, primary_key=True)
    engagement_id       = Column(Integer, ForeignKey("editor_engagements.id"), index=True, unique=True)
    staff_id            = Column(Integer, index=True)
    amount_minor        = Column(Integer, nullable=True)     # estimate in paise; NULL if pending/ambiguous
    currency            = Column(String(8), default="INR")
    match_status        = Column(String(16), default="pending")  # matched | ambiguous | pending
    matched_rule_id     = Column(Integer, nullable=True)
    matched_rule_label  = Column(String(40), default="")
    # financial lifecycle (Phase 5 approval): estimate | pending_verification | approved | on_hold | rejected
    financial_state     = Column(String(20), default="estimate")
    technical_ok        = Column(Boolean, default=False)     # QC approved (Phase 5 sets this)
    final_output_seconds = Column(Integer, nullable=True)
    video_type          = Column(String(60), default="")
    editing_type        = Column(String(80), default="")
    eligible_at         = Column(DateTime, nullable=True)    # stable month-recognition date (Phase 5)
    note                = Column(Text, default="")
    created_at          = Column(DateTime, default=func.now())
    updated_at          = Column(DateTime, default=func.now(), onupdate=func.now())


class EditorPayoutStatement(Base):
    """Canonical monthly payout statement for ONE project-based editor (spec §14).
    One per (staff, period, currency). draft -> finalized -> partially_paid -> paid.
    Totals in paise. A finalized statement is a FROZEN snapshot (see EditorStatementLine);
    later edits/reopens never move money between months or rewrite a finalized total."""
    __tablename__ = "editor_payout_statements"
    __table_args__ = (UniqueConstraint("staff_id", "period", "currency", name="uq_editor_stmt_period"),)
    id              = Column(Integer, primary_key=True)
    staff_id        = Column(Integer, ForeignKey("production_staff_profiles.id"), index=True)
    period          = Column(String(7), index=True)      # IST "YYYY-MM" (eligibility month)
    currency        = Column(String(8), default="INR")
    state           = Column(String(16), default="draft")  # draft | finalized | partially_paid | paid
    statement_no    = Column(String(48), default="")      # stable public ID, assigned at finalize
    # frozen totals (paise) — set at finalize; for a draft these mirror the live computation
    standard_minor    = Column(Integer, default=0)
    urgent_minor      = Column(Integer, default=0)
    adjustments_minor = Column(Integer, default=0)        # authorized +/- adjustments
    total_minor       = Column(Integer, default=0)        # standard + urgent + adjustments
    paid_minor        = Column(Integer, default=0)        # sum of recorded payment allocations
    adjustment_note = Column(String(300), default="")
    issue_date      = Column(DateTime, nullable=True)     # set at finalize
    finalized_at    = Column(DateTime, nullable=True)
    finalized_by    = Column(Integer, nullable=True)      # admin user id
    note            = Column(Text, default="")
    created_at      = Column(DateTime, default=func.now())
    updated_at      = Column(DateTime, default=func.now(), onupdate=func.now())


class EditorStatementLine(Base):
    """Immutable frozen snapshot of one approved earning on a FINALIZED statement (spec §14/§15).
    Created only at finalize-time from the then-current approved ledger; never repriced from
    today's rate table. Line amounts never change after finalize."""
    __tablename__ = "editor_statement_lines"
    id                   = Column(Integer, primary_key=True)
    statement_id         = Column(Integer, ForeignKey("editor_payout_statements.id"), index=True)
    earning_id           = Column(Integer, index=True)
    engagement_id        = Column(Integer, nullable=True)
    source_kind          = Column(String(20), default="")
    source_id            = Column(Integer, nullable=True)
    project_title        = Column(String(200), default="")
    source_title         = Column(String(200), default="")
    video_type           = Column(String(60), default="")
    editing_type         = Column(String(80), default="")
    final_output_seconds = Column(Integer, nullable=True)
    is_urgent            = Column(Boolean, default=False)
    rule_label           = Column(String(40), default="")
    amount_minor         = Column(Integer, default=0)     # frozen paise
    eligible_at          = Column(DateTime, nullable=True)
    submitted_at         = Column(DateTime, nullable=True)
    note                 = Column(String(300), default="")


class EditorStatementPayment(Base):
    """A recorded payment allocation against a finalized statement (spec §14). Recording a payment
    does NOT move money — it is a bookkeeping entry. Admin records; editor confirms receipt."""
    __tablename__ = "editor_statement_payments"
    id                 = Column(Integer, primary_key=True)
    statement_id       = Column(Integer, ForeignKey("editor_payout_statements.id"), index=True)
    amount_minor       = Column(Integer, default=0)
    method             = Column(String(40), default="")   # bank_transfer | upi | cash | other
    reference          = Column(String(80), default="")   # masked/short ref only — no full acct no.
    paid_on            = Column(DateTime, nullable=True)
    actor_id           = Column(Integer, nullable=True)    # admin user id who recorded
    receipt_confirmed  = Column(Boolean, default=False)
    receipt_confirmed_at = Column(DateTime, nullable=True)
    note               = Column(String(300), default="")
    created_at         = Column(DateTime, default=func.now())


class ProductionAttendance(Base):
    """PM-set attendance override for a production staff member on a given IST day.
    Used by the daily report: no work + no override = Leave (default); PM can mark
    'present' with a remark (e.g. did other off-portal work) so it shows as present."""
    __tablename__ = "production_attendance"
    id         = Column(Integer, primary_key=True)
    staff_id   = Column(Integer, index=True)             # ProductionStaffProfile.id
    day        = Column(String(10), index=True)           # IST date "YYYY-MM-DD"
    status     = Column(String(12), default="present")    # present | leave
    remark     = Column(String(400), default="")
    set_by     = Column(Integer, nullable=True)
    updated_at = Column(DateTime, default=func.now())


class ExamDraft(Base):
    """Server-side backup of an in-progress test / DPP draft, so clearing the browser cache or
    switching device never loses a teacher's work. One row per (user, kind). Text-only (no
    base64 images) — kept small."""
    __tablename__ = "exam_drafts"
    id         = Column(Integer, primary_key=True)
    user_id    = Column(Integer, index=True)
    kind       = Column(String(40), index=True, default="test")   # e.g. test_subjective / test_mcq / dpp_x
    data       = Column(_BIGTEXT, default="")                       # JSON string (LONGTEXT — bilingual 200-MCQ drafts >64KB)
    updated_at = Column(DateTime, default=func.now())


class ProductionEvent(Base):
    """Immutable production timeline event. One row per important action."""
    __tablename__ = "production_events"

    id            = Column(Integer, primary_key=True)
    task_id       = Column(Integer, ForeignKey("video_tasks.id"), index=True)
    actor_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    actor_role    = Column(String(24), default="")
    actor_name    = Column(String(120), default="")
    event         = Column(String(40), index=True)         # e.g. editing_started, qc_approved
    prev_state    = Column(String(30), default="")
    new_state     = Column(String(30), default="")
    meta          = Column(Text, default="")               # JSON metadata (optional)
    created_at    = Column(DateTime, default=func.now(), index=True)


class TaskReview(Base):
    """A QC/approval decision (creator review, thumbnail QC, edit QC)."""
    __tablename__ = "task_reviews"

    id               = Column(Integer, primary_key=True)
    task_id          = Column(Integer, ForeignKey("video_tasks.id"), index=True)
    kind             = Column(String(20), index=True)      # creator | thumbnail | edit
    reviewer_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    decision         = Column(String(20))                  # approved | changes | rejected
    remarks          = Column(Text, default="")
    revision_no      = Column(Integer, default=0)
    created_at       = Column(DateTime, default=func.now())


class TaskAttachment(Base):
    """Attachment metadata (screenshots etc.). File bytes live in R2 — only URL/path here."""
    __tablename__ = "task_attachments"

    id               = Column(Integer, primary_key=True)
    task_id          = Column(Integer, ForeignKey("video_tasks.id"), index=True)
    review_id        = Column(Integer, ForeignKey("task_reviews.id"), nullable=True, index=True)
    kind             = Column(String(20), default="review")  # review | thumbnail | brief
    url              = Column(String(600), default="")     # R2 key / URL
    mime             = Column(String(80), default="")
    uploader_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at       = Column(DateTime, default=func.now())


class TeacherRecordingFeedback(Base):
    """Editor -> Teacher constructive feedback about the ORIGINAL recording quality, captured
    atomically at edited-video submission. One ACTIVE row per work-item (normal task OR project
    chapter); older versions are kept with is_active=False so history is preserved. This is a
    distinct, one-directional channel — NOT the PM Editor rating, Teacher edit review, or Graphics
    rating, and it never affects editor performance scores."""
    __tablename__ = "teacher_recording_feedback"

    id             = Column(Integer, primary_key=True)
    work_type      = Column(String(20), default="task", index=True)   # task | chapter
    # exactly ONE of these is set (enforced in code): a normal VideoTask, or a chapter (+ its parent)
    # ondelete CASCADE applies to FRESH DBs (create_all); existing DBs are cleaned by _purge_* on delete.
    video_task_id  = Column(Integer, ForeignKey("video_tasks.id", ondelete="CASCADE"), nullable=True, index=True)
    chapter_id     = Column(Integer, ForeignKey("video_task_chapters.id", ondelete="CASCADE"), nullable=True, index=True)
    editor_id      = Column(Integer, ForeignKey("production_staff_profiles.id"), nullable=True, index=True)
    teacher_id     = Column(Integer, ForeignKey("teacher_profiles.id"), nullable=True, index=True)
    submission_revision = Column(Integer, default=1)
    # per-criterion 1-5; NULL = N/A (reason captured in na_reasons_json)
    fluency_rating          = Column(Integer, nullable=True)
    introduction_rating     = Column(Integer, nullable=True)
    audio_rating            = Column(Integer, nullable=True)
    presentation_rating     = Column(Integer, nullable=True)
    visual_rating           = Column(Integer, nullable=True)
    editing_readiness_rating = Column(Integer, nullable=True)
    na_reasons_json    = Column(Text, default="")      # {criterion: reason} for N/A criteria
    overall_rating     = Column(Float, nullable=True)  # mean of APPLICABLE criteria only (null if all N/A)
    issue_tags_json    = Column(Text, default="")      # JSON array of issue-tag slugs
    remarks            = Column(Text, default="")      # mandatory constructive improvement remark
    timestamped_notes_json = Column(Text, default="")  # JSON array of {ts, category, note} (source recording)
    is_active          = Column(Boolean, default=True, index=True)  # latest version for this work-item
    acknowledged_at    = Column(DateTime, nullable=True)
    acknowledged_by    = Column(Integer, ForeignKey("users.id"), nullable=True)
    created_at         = Column(DateTime, default=func.now())
    updated_at         = Column(DateTime, default=func.now(), onupdate=func.now())


class CreativeEditingBrief(Base):
    """OPTIONAL creative editing ideas the source submitter (Teacher / PM / authorized YouTuber)
    attaches to a video so the assigned Editor knows how to cut it. Work-item scoped (a normal task
    OR one project chapter — exactly one ref). Separate from the PM's Editor Assignment Brief
    (VideoTask.editor_instructions). History is kept via is_active=False older versions."""
    __tablename__ = "creative_editing_briefs"

    id               = Column(Integer, primary_key=True)
    work_type        = Column(String(20), default="task", index=True)   # task | project_chapter
    # ondelete CASCADE applies to FRESH DBs (create_all); existing DBs are cleaned by _purge_* on delete.
    video_task_id    = Column(Integer, ForeignKey("video_tasks.id", ondelete="CASCADE"), nullable=True, index=True)
    chapter_id       = Column(Integer, ForeignKey("video_task_chapters.id", ondelete="CASCADE"), nullable=True, index=True)
    submitted_by_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
    submitted_by_role    = Column(String(20), default="")   # teacher | production_manager | admin | youtuber
    submitted_by_name    = Column(String(160), default="")
    instructions     = Column(Text, default="")
    editing_style_tags_json       = Column(Text, default="")   # JSON array of style-tag slugs
    reference_images_json         = Column(Text, default="")   # JSON array of R2 image URLs
    reference_video_links_json    = Column(Text, default="")   # JSON array of {url,title,note}
    timestamped_instructions_json = Column(Text, default="")   # JSON array of {ts,note} (source recording)
    version          = Column(Integer, default=1)
    is_active        = Column(Boolean, default=True, index=True)
    created_at       = Column(DateTime, default=func.now())
    updated_at       = Column(DateTime, default=func.now(), onupdate=func.now())


class GraphicsTask(Base):
    """Thumbnail work tracked independently of the video's editing lifecycle."""
    __tablename__ = "graphics_tasks"

    id             = Column(Integer, primary_key=True)
    task_id        = Column(Integer, ForeignKey("video_tasks.id"), unique=True, index=True)
    graphics_id    = Column(Integer, ForeignKey("production_staff_profiles.id"), nullable=True, index=True)
    status         = Column(String(20), default="new")     # new | in_progress | submitted | changes | approved
    reference_image = Column(String(600), default="")      # optional reference (R2 url) — NOT base64
    reference_images = Column(Text, default="")            # JSON array of reference URLs (multiple)
    thumbnail_candidates = Column(Text, default="")        # JSON array of designer's thumbnail options
    final_note     = Column(String(400), default="")        # PM note when finalizing a chosen thumbnail
    instructions   = Column(Text, default="")              # thumbnail brief
    thumbnail_url  = Column(String(600), default="")        # submitted thumbnail (R2 url)
    remarks        = Column(Text, default="")               # PM change remarks
    drive_link     = Column(String(600), default="")         # optional Drive link to the thumbnail
    deadline       = Column(DateTime, nullable=True)          # graphics-specific deadline
    priority       = Column(String(12), default="normal")    # normal | urgent
    quality_rating = Column(Integer, nullable=True)          # PM thumbnail quality 1-5
    quality_note   = Column(String(400), default="")         # PM remark — WHY this rating (mandatory in UI)
    quality_dims   = Column(Text, default="")                # JSON per-dimension sub-ratings (concept/design/text/colors/brief)
    revision_count = Column(Integer, default=0)
    started_at     = Column(DateTime, nullable=True)
    submitted_at   = Column(DateTime, nullable=True)
    approved_at    = Column(DateTime, nullable=True)
    created_at     = Column(DateTime, default=func.now())


# ======================================================================
# TRANSLATION QUALITY SYSTEM (subject-aware Hindi engine)
# ======================================================================

class TranslationGlossary(Base):
    """Centralised subject/chapter terminology. Priority: chapter > subject > global.
    Locked terms are enforced (post-translation) so approved terminology always wins."""
    __tablename__ = "translation_glossary"

    id                    = Column(Integer, primary_key=True)
    subject               = Column(String(80), default="", index=True)   # "" = global
    chapter               = Column(String(160), default="", index=True)  # "" = whole subject
    english_term          = Column(String(240), default="", index=True)
    preferred_hindi       = Column(String(240), default="")
    alternate_hindi       = Column(String(240), default="")
    do_not_translate      = Column(Boolean, default=False)   # keep the English term as-is
    transliteration_ok    = Column(Boolean, default=False)
    locked                = Column(Boolean, default=False)   # admin-approved, enforce strictly
    priority              = Column(Integer, default=0)       # higher wins on conflict
    notes                 = Column(Text, default="")
    created_by            = Column(Integer, nullable=True)
    created_at            = Column(DateTime, default=func.now())
    updated_at            = Column(DateTime, default=func.now(), onupdate=func.now())


class TranslationReview(Base):
    """Flagged translations (low confidence / validation issues) awaiting admin review."""
    __tablename__ = "translation_reviews"

    id              = Column(Integer, primary_key=True)
    content_type    = Column(String(30), default="")     # dpp | objective | subjective | mission75 | qbank
    content_id      = Column(Integer, nullable=True, index=True)
    question_ref    = Column(String(60), default="")     # e.g. "Q3.optionB"
    subject         = Column(String(80), default="")
    chapter         = Column(String(160), default="")
    english_text    = Column(Text, default="")
    current_hindi   = Column(Text, default="")
    suggested_hindi = Column(Text, default="")
    issues          = Column(Text, default="")           # JSON list of issue strings
    confidence      = Column(Integer, default=0)         # 0-100
    source          = Column(String(30), default="auto") # auto | scan | manual
    status          = Column(String(20), default="pending", index=True)  # pending | approved | rejected | fixed
    created_at      = Column(DateTime, default=func.now())
    resolved_at     = Column(DateTime, nullable=True)
    resolved_by     = Column(Integer, nullable=True)


class TranslationSetting(Base):
    """Key/value admin controls for the translation engine (verification on/off, etc)."""
    __tablename__ = "translation_settings"

    id     = Column(Integer, primary_key=True)
    key    = Column(String(60), unique=True, index=True)
    value  = Column(Text, default="")


class TranslationVersion(Base):
    """History of every Hindi change (scan-repair / retranslate / review / revert) so
    any translation edit is auditable and reversible."""
    __tablename__ = "translation_versions"

    id            = Column(Integer, primary_key=True)
    content_type  = Column(String(30), default="", index=True)   # exam | lecture
    content_id    = Column(Integer, index=True)
    question_ref  = Column(String(60), default="")               # question | answer | explanation | option:N
    field         = Column(String(40), default="")
    old_value     = Column(Text, default="")
    new_value     = Column(Text, default="")
    reason        = Column(String(40), default="")               # repair | retranslate | review | revert
    created_by    = Column(Integer, nullable=True)
    created_at    = Column(DateTime, default=func.now())


class PmEvent(Base):
    """Production-manager announcement/event shown on recipient dashboards with countdown (§35)."""
    __tablename__ = "pm_events"
    id          = Column(Integer, primary_key=True, index=True)
    title       = Column(String(200))
    description = Column(String(1200), default="")
    event_at    = Column(DateTime, nullable=True)
    image_url   = Column(String(600), default="")
    audience    = Column(String(40), default="all")   # all | teachers | editors | graphics | youtubers
    created_by  = Column(Integer, nullable=True)
    active      = Column(Boolean, default=True)
    created_at  = Column(DateTime, default=func.now())


class VideoTaskComment(Base):
    __tablename__ = "video_task_comments"
    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(Integer, ForeignKey("video_tasks.id", ondelete="CASCADE"), index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    author_name = Column(String(120), default="")
    author_role = Column(String(40), default="")   # teacher / admin / production_manager
    message = Column(Text, default="")
    attachment_url = Column(String(600), default="")   # optional image/screenshot in chat (R2 url)
    audience = Column(String(20), default="creator")    # creator (teacher-facing) | internal (PM/graphics/admin only)
    ref_task_id = Column(Integer, nullable=True)        # optional: which task THIS message is about (WhatsApp-style attach)
    created_at = Column(DateTime, default=func.now())


class VideoTaskChatRead(Base):
    """Per-user read marker for a task's chat thread (one row per user+task+audience).
    Unread = comments in that audience with id > last_read_id and not authored by the user."""
    __tablename__ = "video_task_chat_reads"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    task_id = Column(Integer, ForeignKey("video_tasks.id", ondelete="CASCADE"), index=True)
    audience = Column(String(20), default="")
    last_read_id = Column(Integer, default=0)


class ChatPresence(Base):
    """Live presence for a chat thread: last_seen (online if recent) + typing_until."""
    __tablename__ = "chat_presence"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    task_id = Column(Integer, ForeignKey("video_tasks.id", ondelete="CASCADE"), index=True)
    audience = Column(String(20), default="")
    author_name = Column(String(120), default="")
    last_seen = Column(DateTime, nullable=True)
    typing_until = Column(DateTime, nullable=True)


# ============================================================ COMMUNITY (admin)
# Batch-wise student groups + broadcasts + targeted popups, all with attachments
# (image/pdf/video-link) and per-recipient read/seen/click tracking.
class CommunityGroup(Base):
    """A student group. If batch_id is set, members = all students of that batch
    (dynamic). Extra/explicit members live in community_group_members."""
    __tablename__ = "community_groups"
    id          = Column(Integer, primary_key=True)
    name        = Column(String(160), default="")
    description = Column(String(600), default="")
    batch_id    = Column(Integer, nullable=True, index=True)   # batches.id (dynamic membership)
    source      = Column(String(12), default="batch")         # batch | session | custom
    session_key = Column(String(60), nullable=True)           # for source=session: exam_session value or '__none__'
    icon_color  = Column(String(16), default="")
    created_by  = Column(Integer, nullable=True)
    is_active   = Column(Boolean, default=True)
    created_at  = Column(DateTime, default=func.now())


class CommunityGroupMember(Base):
    """Explicit membership (for custom groups, or extra students on a batch group)."""
    __tablename__ = "community_group_members"
    id         = Column(Integer, primary_key=True)
    group_id   = Column(Integer, index=True)
    user_id    = Column(Integer, index=True)     # users.id of the student
    created_at = Column(DateTime, default=func.now())


class CommunityPost(Base):
    """One message/broadcast/popup. kind: group | broadcast | popup."""
    __tablename__ = "community_posts"
    id           = Column(Integer, primary_key=True)
    kind         = Column(String(16), default="group", index=True)  # group | broadcast | popup
    group_id     = Column(Integer, nullable=True, index=True)       # for kind=group
    title        = Column(String(240), default="")
    body         = Column(Text, default="")
    link         = Column(String(600), default="")                  # video/any URL
    popup_style  = Column(String(16), default="info")               # info | success | alert (popup)
    sender_id    = Column(Integer, nullable=True)
    sender_name  = Column(String(120), default="")
    target_label = Column(String(200), default="")                  # e.g. "Lakshya Science" / "All students"
    target_count = Column(Integer, default=0)                       # how many recipients at send time
    is_active    = Column(Boolean, default=True)
    is_pinned    = Column(Boolean, default=False, index=True)        # pinned message -> top of the group
    edited_at    = Column(DateTime, nullable=True)                   # set when admin edits the message
    poll_options = Column(JSON, nullable=True)                       # list[str] -> is post ek POLL hai
    link_preview = Column(JSON, nullable=True)                       # {title,image,description,site,is_video}
    created_at   = Column(DateTime, default=func.now(), index=True)


class CommunityPollVote(Base):
    """One student's vote on a poll post (single choice; re-vote updates the row)."""
    __tablename__ = "community_poll_votes"
    id         = Column(Integer, primary_key=True)
    post_id    = Column(Integer, index=True)
    user_id    = Column(Integer, index=True)
    option_idx = Column(Integer, default=0)
    created_at = Column(DateTime, default=func.now())


class CommunityAttachment(Base):
    """An attachment on a post — image or pdf (bytes in R2, url here) or a video/link."""
    __tablename__ = "community_attachments"
    id       = Column(Integer, primary_key=True)
    post_id  = Column(Integer, index=True)
    url      = Column(_B64TEXT, nullable=True)   # R2 url/key or base64 data-uri fallback
    mime     = Column(String(80), default="")
    name     = Column(String(240), default="")
    kind     = Column(String(12), default="image")  # image | pdf | video
    created_at = Column(DateTime, default=func.now())


class CommunityRead(Base):
    """One row per recipient of a post — delivery + seen + click tracking."""
    __tablename__ = "community_reads"
    id         = Column(Integer, primary_key=True)
    post_id    = Column(Integer, index=True)
    user_id    = Column(Integer, index=True)   # users.id (student)
    seen_at    = Column(DateTime, nullable=True)
    clicked_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=func.now())


# =============================================
# ACADEMIC CALENDAR (session-wise NIOS exam schedule)
# Admin sets tentative dates per exam session ("April 2027" / "October 2027").
# Students see ONLY their own session (resolved from StudentProfile.exam_session),
# auto-created from a template the first time it is needed and fully editable by admin.
# =============================================
class AcademicCalendar(Base):
    __tablename__ = "academic_calendars"
    id           = Column(Integer, primary_key=True)
    session      = Column(String(40), unique=True, index=True)   # canonical label e.g. "April 2027"
    session_type = Column(String(12), default="")                # "April" | "October"
    year         = Column(Integer, default=0)                    # exam year (e.g. 2027)
    data         = Column(JSON, nullable=True)                   # ordered list of milestone dicts
    youtube_url  = Column(String(500), default="")               # official channel link
    note         = Column(Text, default="")                      # optional custom tentative note (blank = default)
    created_at   = Column(DateTime, default=func.now())
    updated_at   = Column(DateTime, default=func.now(), onupdate=func.now())


class AcademicCalReminderLog(Base):
    """Idempotency log so a tentative-date reminder for a (session, milestone, offset, day)
    is broadcast to students only once, even across restarts / multiple workers."""
    __tablename__ = "academic_cal_reminder_log"
    id         = Column(Integer, primary_key=True)
    rkey       = Column(String(160), unique=True, index=True)   # "April 2027|tma_submission|2|2026-11-13"
    created_at = Column(DateTime, default=func.now())
